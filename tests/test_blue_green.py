"""Tests for the BlueGreen updateStrategy of VastInstance."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import kopf
import pytest

from vastai_operator.handlers.instance import UpdateStrategy
from vastai_operator.launcher import LaunchResult
from vastai_operator.resolver import OrderPick, TemplateSpec
from vastai_operator.vast_client import InstanceState

logger = logging.getLogger("test")

BG_SPEC: dict[str, Any] = {
    "templateRef": {"name": "t"},
    "orderRef": {"name": "o"},
    "healthCheck": {"port": 8080},
    "updateStrategy": {"type": "BlueGreen", "timeoutSeconds": 600},
}


class _Patch:
    def __init__(self) -> None:
        self.status: dict[str, Any] = {}


class _Client:
    def __init__(self, instances: dict[int, InstanceState]) -> None:
        self.instances = dict(instances)
        self.destroyed: list[int] = []

    async def get_instance(self, instance_id: int) -> InstanceState | None:
        return self.instances.get(instance_id)

    async def destroy_instance(self, instance_id: int) -> None:
        self.destroyed.append(instance_id)
        self.instances.pop(instance_id, None)


def _state(iid: int, ports: dict[int, int] | None = None) -> InstanceState:
    return InstanceState(
        id=iid, status="running", public_ip="5.6.7.8", ssh_port=22, dph_total=0.1,
        ports=ports, end_date=None,
    )


def _result(iid: int = 2222) -> LaunchResult:
    return LaunchResult(
        instance_id=iid, offer_id=55,
        template=TemplateSpec(
            name="t", generation=2, image="x", disk_gb=10, env={}, onstart=None, ssh_key=None,
        ),
        order=OrderPick(name="o", generation=3, offer_id=55, price_per_hour=0.1),
    )


def _in_flight(launched_ago: float = 0) -> dict[str, Any]:
    t = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=launched_ago)
    return {
        "instanceId": 1111,
        "rolloverInstanceId": 2222,
        "rolloverOfferId": 55,
        "rolloverLaunchTime": t.isoformat(),
        "rolloverResolvedTemplate": "t@2",
        "rolloverResolvedOrder": "o@3#55",
        "rolloverReason": "BlueGreen",
        "rolloverRequireHealthy": True,
    }


@pytest.fixture(autouse=True)
def _api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAST_API_KEY", "test-key")


def _probe(result: bool, seen: list[str] | None = None) -> Any:
    async def _p(url: str, *, timeout_seconds: float = 5.0) -> tuple[bool, str]:
        if seen is not None:
            seen.append(url)
        return result, "HTTP 200" if result else "HTTP 503"
    return _p


# ---------- config ----------


def test_strategy_defaults_to_recreate() -> None:
    s = UpdateStrategy.from_spec({})
    assert s.blue_green is False
    assert s.timeout_seconds == 1800
    bg = UpdateStrategy.from_spec({"updateStrategy": {"type": "BlueGreen"}})
    assert bg.blue_green is True
    assert bg.require_healthy is True


# ---------- starting: ref change ----------


async def test_ref_change_launches_green_without_destroying_blue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vastai_operator.handlers import instance

    client = _Client({1111: _state(1111)})
    monkeypatch.setattr(instance, "_client_for", lambda spec, ns: client)

    async def _launch(spec: Any, ns: str) -> LaunchResult:
        return _result()

    monkeypatch.setattr(instance, "launch_instance", _launch)
    patch = _Patch()
    diff = [kopf.DiffItem(operation="change", field=("spec", "templateRef", "name"), old="a", new="t")]
    await instance.on_update(
        spec=BG_SPEC, status={"instanceId": 1111}, diff=diff, patch=patch,
        namespace="default", logger=logger,
    )
    assert client.destroyed == []
    assert "instanceId" not in patch.status  # blue still current
    assert patch.status["rolloverInstanceId"] == 2222
    assert patch.status["rolloverReason"] == "BlueGreen"


async def test_ref_change_replaces_stale_in_flight_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vastai_operator.handlers import instance

    client = _Client({1111: _state(1111), 2222: _state(2222)})
    monkeypatch.setattr(instance, "_client_for", lambda spec, ns: client)

    async def _launch(spec: Any, ns: str) -> LaunchResult:
        return _result(3333)

    monkeypatch.setattr(instance, "launch_instance", _launch)
    patch = _Patch()
    diff = [kopf.DiffItem(operation="change", field=("spec", "orderRef", "name"), old="a", new="o")]
    await instance.on_update(
        spec=BG_SPEC, status=_in_flight(), diff=diff, patch=patch,
        namespace="default", logger=logger,
    )
    assert client.destroyed == [2222]
    assert patch.status["rolloverInstanceId"] == 3333


# ---------- starting: template drift ----------


async def test_drift_launches_green_and_keeps_blue(monkeypatch: pytest.MonkeyPatch) -> None:
    from vastai_operator.handlers import instance

    client = _Client({1111: _state(1111)})
    monkeypatch.setattr(instance, "_client_for", lambda spec, ns: client)
    monkeypatch.setattr(instance, "_check_template_drift", lambda s, st, ns: True)
    monkeypatch.setattr(instance, "_live_template_marker", lambda s, ns: "t@2")

    async def _launch(spec: Any, ns: str) -> LaunchResult:
        return _result()

    monkeypatch.setattr(instance, "launch_instance", _launch)
    patch = _Patch()
    await instance.sync_status(
        spec=BG_SPEC, status={"instanceId": 1111, "resolvedTemplate": "t@1"},
        patch=patch, namespace="default", logger=logger,
    )
    assert client.destroyed == []
    assert patch.status["rolloverInstanceId"] == 2222
    assert patch.status["phase"] == "Running"  # blue keeps reporting


async def test_drift_skips_template_that_already_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    from vastai_operator.handlers import instance

    client = _Client({1111: _state(1111)})
    monkeypatch.setattr(instance, "_client_for", lambda spec, ns: client)
    monkeypatch.setattr(instance, "_check_template_drift", lambda s, st, ns: True)
    monkeypatch.setattr(instance, "_live_template_marker", lambda s, ns: "t@2")

    async def _boom(spec: Any, ns: str) -> LaunchResult:
        raise AssertionError("failed template version must not relaunch")

    monkeypatch.setattr(instance, "launch_instance", _boom)
    patch = _Patch()
    await instance.sync_status(
        spec=BG_SPEC,
        status={"instanceId": 1111, "resolvedTemplate": "t@1", "blueGreenFailedTemplate": "t@2"},
        patch=patch, namespace="default", logger=logger,
    )
    assert "rolloverInstanceId" not in patch.status


# ---------- finishing ----------


async def test_green_promoted_after_public_ip_health_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vastai_operator.handlers import instance

    seen: list[str] = []
    monkeypatch.setattr(instance, "probe", _probe(True, seen))
    client = _Client({1111: _state(1111), 2222: _state(2222, ports={8080: 41000})})
    patch = _Patch()
    # No spec.rollover: blue-green must finish without pre-expiry config.
    await instance._maybe_rollover(
        spec=BG_SPEC, status=_in_flight(), patch=patch, state=_state(1111),
        client=client, namespace="default", logger=logger,
    )
    assert seen == ["http://5.6.7.8:41000/healthz"]
    assert client.destroyed == [1111]
    assert patch.status["instanceId"] == 2222
    assert patch.status["resolvedTemplate"] == "t@2"
    assert patch.status["workerHealthy"] is True
    assert patch.status["rolloverReason"] is None
    assert "blue-green update complete" in patch.status["message"].lower()


async def test_blue_kept_while_green_unhealthy(monkeypatch: pytest.MonkeyPatch) -> None:
    from vastai_operator.handlers import instance

    monkeypatch.setattr(instance, "probe", _probe(False))
    client = _Client({1111: _state(1111), 2222: _state(2222, ports={8080: 41000})})
    patch = _Patch()
    await instance._maybe_rollover(
        spec=BG_SPEC, status=_in_flight(launched_ago=60), patch=patch, state=_state(1111),
        client=client, namespace="default", logger=logger,
    )
    assert client.destroyed == []
    assert patch.status == {}


async def test_green_aborted_after_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from vastai_operator.handlers import instance

    monkeypatch.setattr(instance, "probe", _probe(False))
    client = _Client({1111: _state(1111), 2222: _state(2222, ports={8080: 41000})})
    patch = _Patch()
    await instance._maybe_rollover(
        spec=BG_SPEC, status=_in_flight(launched_ago=700), patch=patch, state=_state(1111),
        client=client, namespace="default", logger=logger,
    )
    assert client.destroyed == [2222]  # green killed, blue untouched
    assert "instanceId" not in patch.status
    assert patch.status["rolloverInstanceId"] is None
    assert patch.status["blueGreenFailedTemplate"] == "t@2"
    assert "aborted" in patch.status["message"].lower()

"""Tests for VastAlert event classification, cooldown and recreate."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import kopf
import pytest

from tests.fake_k8s import FakeK8s
from vastai_operator import operations


@pytest.fixture(autouse=True)
def _api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAST_API_KEY", "test-key")


class _Patch:
    def __init__(self) -> None:
        self.status: dict[str, Any] = {}


# ---------- Event classification ----------


def test_classify_terminated_when_instance_disappears() -> None:
    from vastai_operator.handlers.alert import _classify_event

    event = _classify_event(
        {"InstanceTerminated"},
        prev={"lastObservedInstanceId": 100, "lastObservedPhase": "Running"},
        current_instance=None,
    )
    assert event == "InstanceTerminated"


def test_classify_no_event_for_first_observation() -> None:
    from vastai_operator.handlers.alert import _classify_event

    event = _classify_event(
        {"InstanceTerminated", "InstanceFailed"},
        prev={},
        current_instance=None,
    )
    assert event is None


@pytest.mark.parametrize(
    ("enabled", "end", "expected"),
    [
        ({"RentalExpired", "InstanceTerminated"}, "2026-01-01T00:00:00+00:00", "RentalExpired"),
        ({"RentalExpired", "InstanceTerminated"}, "2026-01-09T00:00:00+00:00", "InstanceTerminated"),
        ({"InstanceTerminated"}, "2026-01-01T00:00:00+00:00", "InstanceTerminated"),
        ({"RentalExpired"}, "2026-01-09T00:00:00+00:00", None),
    ],
)
def test_classify_lost_rental_by_its_end_date(
    enabled: set[str], end: str, expected: str | None
) -> None:
    from vastai_operator.handlers.alert import _classify_event

    event = _classify_event(
        enabled,
        prev={"lastObservedPhase": "Running", "lastObservedInstanceId": 5},
        current_instance={
            "status": {
                "phase": "Failed",
                "instanceId": 5,
                "message": "Instance 5 not found on Vast.ai",
                "phaseTransitionTime": "2026-01-01T00:01:00+00:00",
                "rentalEndTime": end,
            }
        },
    )
    assert event == expected


def test_classify_instance_failed_only_on_transition() -> None:
    from vastai_operator.handlers.alert import _classify_event

    enabled = {"InstanceFailed"}
    same = _classify_event(
        enabled,
        prev={"lastObservedPhase": "Failed", "lastObservedInstanceId": 1},
        current_instance={"status": {"phase": "Failed", "instanceId": 1, "message": "x"}},
    )
    assert same is None

    new = _classify_event(
        enabled,
        prev={"lastObservedPhase": "Running", "lastObservedInstanceId": 1},
        current_instance={"status": {"phase": "Failed", "instanceId": 1, "message": "x"}},
    )
    assert new == "InstanceFailed"


def test_classify_disabled_event_not_returned() -> None:
    from vastai_operator.handlers.alert import _classify_event

    event = _classify_event(
        {"RentalExpired"},  # InstanceTerminated NOT enabled
        prev={"lastObservedInstanceId": 100, "lastObservedPhase": "Running"},
        current_instance=None,
    )
    assert event is None


# ---------- Cooldown ----------


def test_cooldown_blocks_repeat_event_within_window() -> None:
    from vastai_operator.handlers.alert import _within_cooldown

    now = dt.datetime.now(dt.UTC).isoformat()
    assert _within_cooldown(
        {"lastEvent": "InstanceTerminated", "lastEventTime": now},
        cooldown_seconds=300,
        event="InstanceTerminated",
    )


def test_cooldown_allows_different_event() -> None:
    from vastai_operator.handlers.alert import _within_cooldown

    now = dt.datetime.now(dt.UTC).isoformat()
    assert not _within_cooldown(
        {"lastEvent": "InstanceTerminated", "lastEventTime": now},
        cooldown_seconds=300,
        event="RentalExpired",
    )


def test_cooldown_zero_disables() -> None:
    from vastai_operator.handlers.alert import _within_cooldown

    now = dt.datetime.now(dt.UTC).isoformat()
    assert not _within_cooldown(
        {"lastEvent": "InstanceTerminated", "lastEventTime": now},
        cooldown_seconds=0,
        event="InstanceTerminated",
    )


# ---------- Recreate path ----------


async def test_recreate_calls_launcher_and_patches_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vastai_operator.handlers import alert
    from vastai_operator.launcher import LaunchResult
    from vastai_operator.resolver import OrderPick, TemplateSpec

    async def _fake_launch(spec: dict[str, Any], ns: str, **_kw: Any) -> LaunchResult:
        return LaunchResult(
            instance_id=4242,
            offer_id=11,
            template=TemplateSpec(
                name="t", generation=1, image="x", disk_gb=10, env={}, onstart=None, ssh_key=None
            ),
            order=OrderPick(name="o", generation=2, offer_id=11, price_per_hour=0.1),
        )

    monkeypatch.setattr(alert, "launch_instance", _fake_launch)

    k8s = FakeK8s()
    obj = k8s.add("vastinstances", "vinst-1",
                  spec={"templateRef": {"name": "t"}, "orderRef": {"name": "o"}})
    monkeypatch.setattr(operations, "_custom", lambda: k8s)
    monkeypatch.setattr(alert, "_custom", lambda: k8s)

    new_id = await alert._do_recreate(
        namespace="default", instance_name="vinst-1", instance_obj=obj,
        logger=logging.getLogger("test"),
    )
    assert new_id == 4242
    assert obj["status"]["instanceId"] == 4242
    assert obj["status"]["phase"] == "Creating"


async def test_recreate_skips_when_instance_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from vastai_operator.handlers import alert

    result = await alert._do_recreate(
        namespace="default",
        instance_name="gone",
        instance_obj=None,
        logger=logging.getLogger("test"),
    )
    assert result is None


# ---------- A failed recreate is not forgotten ----------


class _Watched:
    """Ticks a VastAlert the way kopf does: the patch is stored after errors too."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, status: dict[str, Any]) -> None:
        from vastai_operator.handlers import alert

        self.alert = alert
        self.instance = {"metadata": {"uid": "u"}, "spec": {}, "status": status}
        self.spec: dict[str, Any] = {
            "instanceRef": {"name": "i"}, "events": ["InstanceStopped", "OperationBlocked"],
            "pollIntervalSeconds": 0, "actions": {"recreate": True},
        }
        self.status: dict[str, Any] = {"lastObservedPhase": "Running", "lastObservedInstanceId": 7}
        self.outcomes: list[Any] = []
        self.calls = 0
        monkeypatch.setattr(alert, "_read_instance", lambda ns, name: self.instance)
        monkeypatch.setattr(alert, "_do_recreate", self._recreate)

    async def _recreate(self, **_: Any) -> int | None:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def tick(self) -> None:
        patch = _Patch()
        try:
            await self.alert.watch(
                spec=self.spec, status=self.status, patch=patch, namespace="d",
                logger=logging.getLogger("test"),
            )
        finally:
            self.status.update(patch.status)


@pytest.mark.parametrize("error", [kopf.TemporaryError("no offers"), kopf.PermanentError("no key")])
async def test_failed_recreate_is_retried_until_it_works(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    watched = _Watched(monkeypatch, {"phase": "Stopped", "instanceId": 7})
    watched.outcomes = [error, 8]
    with pytest.raises(kopf.TemporaryError):
        await watched.tick()
    assert "recreate failed" in watched.status["message"]
    # The old rental was destroyed before the launch failed: another phase now.
    watched.instance["status"] = {
        "phase": "Failed", "instanceId": 7, "message": "Instance 7 not found on Vast.ai",
    }
    await watched.tick()  # inside the cooldown of the event
    assert watched.calls == 2
    assert watched.status["recreateCount"] == 1
    assert watched.status["pendingRecreate"] is None


async def test_pending_recreate_is_dropped_when_the_instance_recovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watched = _Watched(monkeypatch, {"phase": "Stopped", "instanceId": 7})
    watched.outcomes = [kopf.TemporaryError("no offers")]
    with pytest.raises(kopf.TemporaryError):
        await watched.tick()
    watched.instance["status"] = {"phase": "Running", "instanceId": 7}
    await watched.tick()
    assert watched.calls == 1
    assert watched.status["pendingRecreate"] is None
    assert watched.status["phase"] == "Watching"


async def test_recreate_waits_until_the_block_is_lifted(monkeypatch: pytest.MonkeyPatch) -> None:
    watched = _Watched(monkeypatch, {"phase": "Stopped", "instanceId": 7, "operationBlocked": "x"})
    watched.outcomes = [8]
    await watched.tick()
    await watched.tick()
    assert watched.calls == 0
    watched.instance["status"].pop("operationBlocked")
    await watched.tick()
    assert watched.calls == 1


async def test_without_recreate_the_event_is_only_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    watched = _Watched(monkeypatch, {"phase": "Stopped", "instanceId": 7})
    watched.spec["actions"] = {}
    await watched.tick()
    assert watched.calls == 0
    assert watched.status["lastEvent"] == "InstanceStopped"
    assert "pendingRecreate" not in watched.status


async def test_event_inside_the_cooldown_is_deferred(monkeypatch: pytest.MonkeyPatch) -> None:
    watched = _Watched(monkeypatch, {"phase": "Stopped", "instanceId": 7})
    now = dt.datetime.now(dt.UTC).isoformat()
    watched.status.update(lastEvent="InstanceStopped", lastEventTime=now)
    await watched.tick()
    assert watched.calls == 0
    assert watched.status["lastObservedPhase"] == "Running"


async def test_poll_interval_of_the_alert_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    watched = _Watched(monkeypatch, {"phase": "Stopped", "instanceId": 7})
    watched.spec["pollIntervalSeconds"] = 600
    watched.status["lastObservedAt"] = dt.datetime.now(dt.UTC).isoformat()
    before = dict(watched.status)
    await watched.tick()
    assert watched.status == before
    watched.status["lastObservedAt"] = "2026-01-01T00:00:00+00:00"
    watched.outcomes = [8]
    await watched.tick()
    assert watched.status["recreateCount"] == 1


async def test_recreate_left_to_the_controller_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watched = _Watched(monkeypatch, {"phase": "Stopped", "instanceId": 7})
    watched.outcomes = [None]
    await watched.tick()
    assert watched.calls == 1
    assert watched.status["pendingRecreate"] is None
    assert "recreateCount" not in watched.status
    assert "lastRecreateTime" not in watched.status

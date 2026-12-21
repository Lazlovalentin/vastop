"""Cross-resource lookups and Secret handling, including every failure."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import kopf
import pytest
from kubernetes.client import ApiException

from tests.fake_k8s import FakeK8s
from vastai_operator import resolver
from vastai_operator.handlers import alert


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


class FakeCore:
    def __init__(self, data: dict[str, str] | None = None, status: int | None = None) -> None:
        self._data, self._status = data, status

    def read_namespaced_secret(self, *, name: str, namespace: str) -> Any:
        if self._status:
            raise ApiException(status=self._status)
        encoded = {k: _b64(v) for k, v in (self._data or {}).items()}
        return SimpleNamespace(data=encoded or None)


def _secret(monkeypatch: pytest.MonkeyPatch, *args: Any, **kwargs: Any) -> None:
    monkeypatch.setattr(resolver.k8s_client, "CoreV1Api", lambda: FakeCore(*args, **kwargs))


class BrokenApi:
    def __getattr__(self, _name: str) -> Any:
        def _raise(**_: Any) -> None:
            raise ApiException(status=500)

        return _raise


# ---------- references ----------


@pytest.mark.parametrize("fetch", [resolver.fetch_template, resolver.fetch_order_pick])
def test_missing_and_unreadable_refs_are_retried(
    monkeypatch: pytest.MonkeyPatch, fetch: Any
) -> None:
    monkeypatch.setattr(resolver, "_custom", FakeK8s)
    with pytest.raises(kopf.TemporaryError, match="ns/x not found"):
        fetch("ns", "x")
    monkeypatch.setattr(resolver, "_custom", BrokenApi)
    with pytest.raises(kopf.TemporaryError, match="Error reading"):
        fetch("ns", "x")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ({}, "no hash"),
        ({"vastTemplateHash": "h", "phase": "Drifted"}, "waiting for Ready"),
        ({"vastTemplateHash": "h", "phase": "Ready", "syncedGeneration": 0}, "not synced yet"),
    ],
)
def test_template_that_is_not_ready_is_not_launched(
    monkeypatch: pytest.MonkeyPatch, status: dict[str, Any], message: str
) -> None:
    k8s = FakeK8s()
    k8s.add("vasttemplates", "t", spec={"image": "x"}, status=status)
    monkeypatch.setattr(resolver, "_custom", lambda: k8s)
    with pytest.raises(kopf.TemporaryError, match=message):
        resolver.fetch_template("ns", "t")


def test_order_ids_of_unknown_type_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    k8s = FakeK8s()
    k8s.add("vastorders", "o", status={"matchingOffers": [
        {"id": 1, "pricePerHour": 0.1, "hostId": "n/a", "machineId": 5}]})
    monkeypatch.setattr(resolver, "_custom", lambda: k8s)
    pick = resolver.fetch_order_pick("ns", "o")
    assert (pick.host_id, pick.machine_id) == (None, 5)
    with pytest.raises(kopf.TemporaryError, match="no usable"):
        resolver.fetch_order_candidates("ns", "o", exclude_hosts={("machineId", 5)})


def test_generation_without_metadata() -> None:
    assert resolver._generation({}) == 0


# ---------- Secrets ----------


def test_secret_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _secret(monkeypatch, {"KEY": " v \n"})
    assert resolver.read_secret_value("ns", "s", "KEY") == "v"
    with pytest.raises(kopf.PermanentError, match="missing key OTHER"):
        resolver.read_secret_value("ns", "s", "OTHER")
    _secret(monkeypatch, None)
    with pytest.raises(kopf.PermanentError, match="missing key"):
        resolver.read_secret_value("ns", "s", "KEY")


@pytest.mark.parametrize("read", [
    lambda: resolver.read_secret_value("ns", "s", "KEY"),
    lambda: resolver.read_secret_data("ns", "s"),
    lambda: alert._read_webhook("ns", {"name": "s"}),
])
def test_unreadable_secret_is_retried(monkeypatch: pytest.MonkeyPatch, read: Any) -> None:
    _secret(monkeypatch, status=404)
    with pytest.raises(kopf.TemporaryError, match="ns/s"):
        read()


def test_api_key_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VAST_API_KEY", raising=False)
    with pytest.raises(kopf.PermanentError, match="VAST_API_KEY"):
        resolver.resolve_api_key({}, "ns")
    monkeypatch.setenv("VAST_API_KEY", "from-env")
    assert resolver.resolve_api_key({}, "ns") == "from-env"
    _secret(monkeypatch, {"VAST_API_KEY": "from-secret", "alt": "from-alt"})
    assert resolver.resolve_api_key({"apiKeySecretRef": {"name": "s"}}, "ns") == "from-secret"
    ref = {"apiKeySecretRef": {"name": "s", "key": "alt"}}
    assert resolver.resolve_api_key(ref, "ns") == "from-alt"


def test_slack_webhook_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    _secret(monkeypatch, {"SLACK_WEBHOOK_URL": "https://hook\n"})
    assert alert._read_webhook("ns", {"name": "s"}) == "https://hook"
    with pytest.raises(kopf.PermanentError, match="missing key other"):
        alert._read_webhook("ns", {"name": "s", "key": "other"})


# ---------- registry login from a pull secret ----------


def _config(**auths: dict[str, str]) -> str:
    return json.dumps({"auths": {k.replace("_", "."): v for k, v in auths.items()}})


def test_docker_login_from_a_pull_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(ghcr_io={"auth": _b64("bob:p:w")}, reg_example={"username": "u", "password": "p"})
    _secret(monkeypatch, {".dockerconfigjson": config})
    assert resolver.read_docker_login("ns", "s", "ghcr.io") == "ghcr.io bob p:w"
    assert resolver.read_docker_login("ns", "s", "reg.example") == "reg.example u p"
    _secret(monkeypatch, {"other": "x"})
    with pytest.raises(kopf.PermanentError, match="has no"):
        resolver.read_docker_login("ns", "s")


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ("{not json", "Malformed"),
        ("{}", "no auths"),
        (_config(a_io={"auth": _b64("u:p")}, b_io={"auth": _b64("u:p")}), "2 registries"),
        (_config(a_io={"username": "u"}), "no usable credentials"),
    ],
)
def test_unusable_docker_config(config: str, message: str) -> None:
    with pytest.raises(kopf.PermanentError, match=message):
        resolver.docker_login_from_config(config, "c.io")

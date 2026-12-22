"""The tunnel process: handlers, startup and metrics."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import threading
from typing import Any

import kopf
import pytest
from prometheus_client import CollectorRegistry, generate_latest

from vastai_operator import leadership
from vastai_operator import metrics as operator_metrics
from vastai_operator.cloudflare import __main__ as entrypoint
from vastai_operator.cloudflare import controller, metrics
from vastai_operator.cloudflare.settings import CloudflareSettings
from vastai_operator.cloudflare.tunnels import CleanupPendingError

SETTINGS = (
    f'{{"accountId": "{"a" * 32}", "zoneId": "{"b" * 32}", "zone": "example.com",'
    ' "roles": {"media": {"port": 8000}}}'
)
LIST_HANDLERS = """
import kopf, sys
import vastai_operator.{module}
registry = kopf.get_default_registry()
print(sorted({{h.selector.any_name for part in (registry._changing, registry._spawning)
              for h in part._handlers}}))
print("vastai_operator.handlers" in sys.modules)
"""


@pytest.mark.parametrize("module, tunnels", [("cloudflare.controller", True), ("handlers", False)])
def test_each_process_has_only_its_own_handlers(module: str, tunnels: bool) -> None:
    out = subprocess.run(
        [sys.executable, "-c", LIST_HANDLERS.format(module=module)],
        capture_output=True, text=True, check=True, env=os.environ | {"VAST_CLOUDFLARE": SETTINGS},
    ).stdout.splitlines()
    assert (out[0] == "['vasttunnels']") is tunnels
    assert ("vasttunnels" in out[0]) is tunnels
    assert (out[1] == "True") is not tunnels


class FakeTunnels:
    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.pending = False

    def reconcile(self, *args: str) -> None:
        self.calls.append(("reconcile", *args))

    def cleanup(self, *args: str) -> None:
        self.calls.append(("cleanup", *args))
        if self.pending:
            raise CleanupPendingError("HTTP 500", 77)


def test_handlers_delegate(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTunnels()
    monkeypatch.setattr(controller, "_tunnels", fake)
    controller.reconcile(namespace="prod", name="l1", uid="u")
    controller.remove(namespace="prod", name="l1", uid="u")
    assert fake.calls == [("reconcile", "prod", "l1", "u"), ("cleanup", "prod", "l1", "u")]
    fake.pending = True
    with pytest.raises(kopf.TemporaryError, match="HTTP 500") as caught:
        controller.remove(namespace="prod", name="l1", uid="u")
    assert caught.value.delay == 77


async def test_startup_waits_for_the_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def _start() -> None:
        order.append("lease")

    async def _stop() -> None:
        order.append("stopped")

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "t")
    monkeypatch.setattr(controller, "load_config", lambda _: order.append("kubernetes"))
    monkeypatch.setattr(controller, "Tunnels", lambda *_: FakeOrphans())
    monkeypatch.setattr(controller, "_tunnels", None)
    monkeypatch.setattr(controller, "watch_orphans", lambda find: order.append("orphans"))
    monkeypatch.setattr(leadership, "start", _start)
    monkeypatch.setattr(leadership, "stop", _stop)
    settings = kopf.OperatorSettings()
    await controller.configure(settings=settings)
    await controller.hand_over()
    assert order == ["kubernetes", "lease", "orphans", "stopped"]
    assert settings.persistence.finalizer == "vast.ai/tunnel-finalizer"


class FakeOrphans:
    @staticmethod
    def orphans() -> list[str]:
        return []


def test_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(entrypoint.kopf, "run", lambda **kw: ran.append(kw))
    monkeypatch.setattr(operator_metrics, "serve", lambda **kw: ran.append(kw))
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="CLOUDFLARE_API_TOKEN"):
        entrypoint.main()
    config = operator_metrics.CONFIG
    settings = CloudflareSettings.from_json(SETTINGS)
    monkeypatch.setattr(entrypoint, "CONFIG", type("C", (), {
        "cloudflare": settings, "cloudflare_token_env": config.cloudflare_token_env}))
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "t")
    assert entrypoint.main() == 0
    assert isinstance(ran[0]["collector"], metrics.TunnelCollector)
    assert ran[1] == {"standalone": True, "clusterwide": True}


# ---------- metrics ----------


def _ago(seconds: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=seconds)).isoformat()


def _obj(name: str, provisioned: str | None = None, **meta: Any) -> dict[str, Any]:
    status = {"conditions": [{
        "type": "Provisioned", "status": provisioned, "reason": "Why",
        "lastTransitionTime": _ago(100),
    }]} if provisioned else {}
    return {
        "metadata": {"namespace": "prod", "name": name, "creationTimestamp": _ago(500), **meta},
        "spec": {"instance": {"name": "gpu"}}, "status": status,
    }


def _scrape(objects: list[dict[str, Any]], leader: bool = True) -> dict[str, float]:
    registry = CollectorRegistry()
    registry.register(metrics.TunnelCollector(lambda: objects, lambda: leader))
    lines = generate_latest(registry).decode().splitlines()
    return {k: float(v) for k, v in (x.rsplit(" ", 1) for x in lines if x[0] != "#")}


def test_metrics_show_only_what_is_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_orphans", 2)
    found = _scrape([
        _obj("ok", "True"), _obj("bad", "False"), _obj("new"),
        _obj("going", "True", deletionTimestamp=_ago(50)),
    ])

    def _series(metric: str, name: str, reason: str = "") -> str:
        extra = f'reason="{reason}",' if reason else ""
        return f'vastop_tunnel_{metric}{{namespace="prod",{extra}vastinstance="gpu",vasttunnel="{name}"}}'

    assert found == {
        "vastop_tunnel_leader": 1, "vastop_tunnel_orphans": 2,
        _series("unprovisioned_seconds", "bad", "Why"): pytest.approx(100, abs=5),
        _series("unprovisioned_seconds", "new", "Pending"): pytest.approx(500, abs=5),
        _series("cleanup_seconds", "going"): pytest.approx(50, abs=5),
    }


def test_standby_reports_no_tunnels() -> None:
    assert _scrape([_obj("bad", "False")], leader=False) == {"vastop_tunnel_leader": 0}


def test_unknown_number_of_orphans_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(metrics, "_orphans", None)
    metrics.check_orphans(lambda: ["gpu-1"])
    assert _scrape([])["vastop_tunnel_orphans"] == 1
    assert "gpu-1" in caplog.text

    def _fails() -> list[str]:
        raise RuntimeError("no answer")

    metrics.check_orphans(_fails)
    assert "vastop_tunnel_orphans" not in _scrape([])


def test_orphans_are_watched_in_the_background(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_orphans", None)
    looked = threading.Event()

    def _find() -> list[str]:
        looked.set()
        return []

    metrics.watch_orphans(_find)
    assert looked.wait(5)


def test_lister_reads_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    class Api:
        @staticmethod
        def list_cluster_custom_object(*args: Any, **_: Any) -> dict[str, Any]:
            return {"items": [{"plural": args[2]}], "metadata": {}}

    lister = operator_metrics.InstanceLister()
    monkeypatch.setattr(lister, "_client", Api)
    assert list(lister.tunnels()) == [{"plural": "vasttunnels"}]

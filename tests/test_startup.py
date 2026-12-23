"""Process entry point, kopf startup/cleanup and environment configuration."""

from __future__ import annotations

import runpy
from pathlib import Path
from typing import Any

import kopf
import pytest
from kubernetes import client as k8s_client

from vastai_operator import config, handlers, leadership, metrics


def test_entry_point_runs_kopf_clusterwide(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(kopf, "run", lambda **kw: seen.update(kw))
    monkeypatch.setattr(metrics, "serve", lambda **kw: seen.update(kw))
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module("vastai_operator", run_name="__main__")
    assert exit_info.value.code == 0
    assert seen == {
        "standalone": True, "clusterwide": True, "is_leader": leadership.is_active,
    }


@pytest.mark.parametrize("in_cluster", [True, False])
async def test_startup_configures_kopf_then_waits_for_the_lease(
    monkeypatch: pytest.MonkeyPatch, in_cluster: bool
) -> None:
    order: list[str] = []

    def _in_cluster() -> None:
        if not in_cluster:
            raise handlers.k8s_config.ConfigException("not in a cluster")
        order.append("in-cluster")

    async def _start() -> None:
        order.append("lease")

    monkeypatch.setattr(handlers.k8s_config, "load_incluster_config", _in_cluster)
    monkeypatch.setattr(
        handlers.k8s_config, "load_kube_config", lambda: order.append("kubeconfig"))
    monkeypatch.setattr(leadership, "start", _start)
    settings = kopf.OperatorSettings()
    await handlers.configure(settings=settings)
    assert order == ["in-cluster" if in_cluster else "kubeconfig", "lease"]
    assert settings.persistence.finalizer == "vast.ai/instance-finalizer"


async def test_cleanup_hands_the_lease_over(monkeypatch: pytest.MonkeyPatch) -> None:
    stopped: list[bool] = []

    async def _stop() -> None:
        stopped.append(True)

    monkeypatch.setattr(leadership, "stop", _stop)
    await handlers.hand_over()
    assert stopped == [True]


def test_lease_namespace_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mounted = tmp_path / "namespace"
    monkeypatch.setattr(config, "_IN_CLUSTER_NAMESPACE", mounted)
    monkeypatch.delenv("VAST_LEASE_NAMESPACE", raising=False)
    assert config._lease_namespace() == ""
    mounted.write_text("vastop-system\n")
    assert config._lease_namespace() == "vastop-system"
    monkeypatch.setenv("VAST_LEASE_NAMESPACE", "other")
    assert config._lease_namespace() == "other"


@pytest.mark.parametrize(
    "module",
    ["account_env", "operations", "resolver", "handlers.alert", "handlers.group",
     "handlers.template"],
)
def test_kubernetes_access_uses_the_loaded_configuration(module: str) -> None:
    """Every other test replaces ``_custom``; this one loads the module afresh."""
    found = runpy.run_module(f"vastai_operator.{module}")
    assert isinstance(found["_custom"](), k8s_client.CustomObjectsApi)


@pytest.mark.parametrize(
    ("module", "missing"),
    [("cloudflare", "VAST_CLOUDFLARE"),
     ("enrollment_service", "VAST_ENROLLMENT_TRUST_DOMAIN")],
)
def test_other_processes_name_the_missing_setting(module: str, missing: str) -> None:
    with pytest.raises(SystemExit, match=missing):
        runpy.run_module(f"vastai_operator.{module}", run_name="__main__")

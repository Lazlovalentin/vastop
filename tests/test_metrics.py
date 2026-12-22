from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any

import pytest

from vastai_operator import __main__ as entrypoint
from vastai_operator import metrics


def _obj(name: str, status: dict[str, Any] | None = None, **meta: Any) -> dict[str, Any]:
    return {"metadata": {"namespace": "prod", "name": name, **meta}, "status": status}


@pytest.fixture
def scrape():
    servers = []

    def _scrape(list_instances, leader: bool = True) -> str:
        server = metrics.serve(0, is_leader=lambda: leader, list_instances=list_instances)
        servers.append(server)
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/metrics") as resp:
            return resp.read().decode()

    yield _scrape
    for server in servers:
        server.shutdown()
        server.server_close()


def test_exposes_problem_info_and_last_event(scrape):
    text = scrape(
        lambda: [
            _obj(
                "gpu",
                {
                    "phase": "Stopped",
                    "instanceId": 7,
                    "lastEvents": {"InstanceStopped": "2026-01-01T00:00:00+00:00", "Bad": "?"},
                },
            )
        ]
    )
    key = 'namespace="prod",vastinstance="gpu"'
    assert "vastop_leader 1.0" in text
    assert f'vastop_instance_info{{instance_id="7",{key[:16]},phase="Stopped",vastinstance="gpu"}} 1.0' in text
    assert f'vastop_instance_problem{{event="InstanceStopped",{key}}} 1.0' in text
    assert (
        f'vastop_instance_last_event_timestamp_seconds{{event="InstanceStopped",{key}}} 1.7672256e+09'
        in text
    )
    assert "Bad" not in text


def test_new_and_deleted_instances_have_no_problem(scrape):
    text = scrape(
        lambda: [
            _obj("new"),
            _obj("leaving", {"phase": "Failed"}, deletionTimestamp="2026-01-01T00:00:00Z"),
        ]
    )
    assert 'phase="Pending",vastinstance="new"' in text
    assert "leaving" not in text
    assert "vastop_instance_problem{" not in text


def test_standby_reports_no_instances(scrape):
    text = scrape(lambda: pytest.fail("a standby must not list"), leader=False)
    assert "vastop_leader 0.0" in text
    assert "vastop_instance" not in text


def test_failed_list_fails_the_scrape(scrape):
    def broken():
        raise RuntimeError("API down")

    with pytest.raises((urllib.error.HTTPError, ConnectionError, OSError)):
        scrape(broken)


def test_lister_follows_pages_with_one_client(monkeypatch):
    calls: list[str] = []

    class Api:
        def __init__(self, client: Any) -> None:
            calls.append("client")

        def list_cluster_custom_object(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            assert args == ("vast.ai", "v1alpha1", "vastinstances")
            calls.append(kwargs["_continue"])
            if not kwargs["_continue"]:
                return {"items": [_obj("a")], "metadata": {"continue": "p2"}}
            return {"items": [_obj("b")], "metadata": {}}

    monkeypatch.setattr(metrics, "load_config", lambda configuration: None)
    monkeypatch.setattr(metrics.k8s_client, "CustomObjectsApi", Api)
    lister = metrics.InstanceLister()
    assert [o["metadata"]["name"] for o in lister()] == ["a", "b"]
    assert len(list(lister())) == 2
    assert calls == ["client", "", "p2", "", "p2"]


@pytest.mark.parametrize("in_cluster", [True, False])
def test_load_config_falls_back_to_kubeconfig(monkeypatch, in_cluster):
    used = []

    def incluster(client_configuration):
        if not in_cluster:
            raise metrics.k8s_config.ConfigException("not in a pod")
        used.append("incluster")

    monkeypatch.setattr(metrics.k8s_config, "load_incluster_config", incluster)
    monkeypatch.setattr(
        metrics.k8s_config, "load_kube_config", lambda client_configuration: used.append("kubeconfig")
    )
    metrics.load_config(object())
    assert used == ["incluster" if in_cluster else "kubeconfig"]


def test_operator_runs_without_metrics_when_the_port_is_taken(monkeypatch, caplog):
    def taken(*args: Any, **kwargs: Any) -> None:
        raise OSError("address already in use")

    started = []
    monkeypatch.setattr(metrics, "start_http_server", taken)
    monkeypatch.setattr(entrypoint.kopf, "run", lambda **kwargs: started.append(kwargs))
    assert entrypoint.main() == 0
    assert started
    assert "address already in use" in caplog.text


def test_certificate_expiry_of_valid_identities(monkeypatch):
    def _record(rental: int | None, **spec: Any) -> dict[str, Any]:
        owner = {"namespace": "prod", "name": "gpu", "uid": "u"}
        issued = {"certificate": {"notAfter": "2026-01-01T00:00:00+00:00"}} if rental else {}
        return {"spec": {"instance": owner, "rentalId": rental, **spec}, "status": issued}

    class Api:
        def __init__(self, client: Any) -> None:
            """No connection is needed."""

        def list_cluster_custom_object(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"items": []}

        def list_namespaced_custom_object(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            assert args == ("vast.ai", "v1alpha1", "vast-enrollment", "vastenrollments")
            return {"items": [_record(7), _record(8, revokedAt="now"), _record(None)]}

    monkeypatch.setattr(metrics, "load_config", lambda configuration: None)
    monkeypatch.setattr(metrics.k8s_client, "CustomObjectsApi", Api)
    monkeypatch.setattr(metrics.enrollment, "enabled", lambda: True)
    server = metrics.serve(0, is_leader=lambda: True)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/metrics") as resp:
            text = resp.read().decode()
    finally:
        server.shutdown()
        server.server_close()
    found = [line for line in text.splitlines()
             if line.startswith("vastop_worker_certificate_expiry_timestamp_seconds{")]
    assert found == [
        "vastop_worker_certificate_expiry_timestamp_seconds"
        '{namespace="prod",rental_id="7",vastinstance="gpu"} 1.7672256e+09'
    ]

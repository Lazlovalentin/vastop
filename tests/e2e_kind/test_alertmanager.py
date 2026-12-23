"""Alerts travel operator -> Prometheus -> Alertmanager -> receiver, and back to resolved.

Installs kube-prometheus-stack into the kind cluster (needs internet access),
so use a cluster of its own:

    kind create cluster --name vastop-alerts      # then load the images, see conftest
    VASTOP_E2E_KIND=kind-vastop-alerts uv run pytest tests/e2e_kind/test_alertmanager.py -v
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from .harness import (
    CHART,
    HEALTH_CHECK,
    NAMESPACE,
    SYSTEM_NS,
    Cluster,
    FakeAdmin,
    instance_cr,
    order_cr,
    template_cr,
    wait_until,
)
from .test_o03_placement import _group_cr

HERE = Path(__file__).parent
MONITORING_NS = "monitoring"
STACK_VERSION = "96.8.1"
LABELS = {"release": "kps"}  # what this Prometheus selects, as in most installs
METRICS = {
    "podMonitor": {"enabled": True, "labels": LABELS, "interval": "3s"},
    "prometheusRule": {
        "enabled": True,
        "labels": LABELS,
        "eventHoldSeconds": 15,
        "keepFiringFor": "5s",
        "operatorDownFor": "5s",
        "creditLowFor": "5s",
    },
}

Alerts = Callable[[], list[dict[str, Any]]]


def _deploy_recorder(cluster: Cluster) -> None:
    labels = {"app": "alert-recorder"}
    source = (HERE / "alert_recorder.py").read_text()
    container = {
        "name": "recorder",
        "image": "vastop-fakevast:e2e",  # any image with Python
        "imagePullPolicy": "Never",
        "command": ["python", "-u", "-c", source],
        "ports": [{"containerPort": 8080}],
        "readinessProbe": {"tcpSocket": {"port": 8080}, "periodSeconds": 1},
    }
    # A recorder left from an earlier run would answer with its alerts.
    cluster.kubectl(
        "delete", "deploy", "alert-recorder", "-n", NAMESPACE,
        "--ignore-not-found", "--cascade=foreground",
    )
    cluster.apply(
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "alert-recorder"},
            "spec": {
                "selector": {"matchLabels": labels},
                "template": {"metadata": {"labels": labels}, "spec": {"containers": [container]}},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "alert-recorder"},
            "spec": {"selector": labels, "ports": [{"port": 8080}]},
        },
    )
    cluster.kubectl(
        "rollout", "status", "-n", NAMESPACE, "deploy/alert-recorder", "--timeout=120s"
    )


def _deploy_monitoring(cluster: Cluster) -> None:
    _deploy_recorder(cluster)
    cluster.helm(
        "upgrade", "--install", "kps", "kube-prometheus-stack",
        "--repo", "https://prometheus-community.github.io/helm-charts",
        "--version", STACK_VERSION, "-n", MONITORING_NS, "--create-namespace",
        "-f", str(HERE / "monitoring-values.yaml"), "--wait", "--timeout", "8m",
    )


@pytest.fixture(scope="module")
def alerts(cluster: Cluster) -> Iterator[Alerts]:
    _deploy_monitoring(cluster)
    # Tests scale the Deployment with kubectl, which Helm 4 refuses to overwrite.
    cluster.helm("uninstall", "vastop", "-n", SYSTEM_NS, "--ignore-not-found", "--wait")
    # Two replicas: the standby is scraped as well and must not add alerts.
    cluster.install_operator(CHART, "vastop", "e2e", replicas=2, metrics=METRICS,
                             config={"accountPollIntervalSeconds": 3})
    with cluster.port_forward("svc/alert-recorder", 8080) as base:

        def read() -> list[dict[str, Any]]:
            try:
                with urllib.request.urlopen(base, timeout=5) as resp:
                    return json.loads(resp.read())
            except OSError:  # the port-forward is still starting
                return []

        yield read


def _wait(alerts: Alerts, name: str, status: str, instance: str | None = None) -> dict[str, Any]:
    def match() -> dict[str, Any] | None:
        for alert in alerts():
            labels = alert["labels"]
            if (labels["alertname"], alert["status"], labels.get("vastinstance")) == (
                name, status, instance,
            ):
                return alert
        return None

    return wait_until(match, timeout=150, what=f"{name} {status}")


def _wait_any(alerts: Alerts, name: str, status: str) -> dict[str, Any]:
    """For a VastInstance whose name the test does not know."""
    return wait_until(
        lambda: next(
            (a for a in alerts() if (a["labels"]["alertname"], a["status"]) == (name, status)),
            None,
        ),
        timeout=150, what=f"{name} {status}",
    )


def _rent(cluster: Cluster, name: str, **spec: Any) -> int:
    cluster.apply(template_cr("tmpl"), order_cr("order"))
    cluster.apply(instance_cr(name, "tmpl", "order", **spec))
    return wait_until(
        lambda: (s := cluster.status("vastinstances", name)).get("phase") == "Running"
        and s["instanceId"],
        what=f"{name} running",
    )


def test_lost_rental_fires_and_resolves(cluster: Cluster, fake: FakeAdmin, alerts: Alerts) -> None:
    lost = _rent(cluster, "lost")
    fake.kill_instance(lost)

    alert = _wait(alerts, "VastInstanceTerminated", "firing", "lost")
    assert alert["labels"]["namespace"] == NAMESPACE
    assert alert["labels"]["severity"] == "warning"
    assert "phase failed" in alert["annotations"]["description"].lower()
    assert str(lost) in alert["annotations"]["description"]

    cluster.patch_spec(
        "vastinstances", "lost",
        {"restartPolicy": "Always", "restartGraceSeconds": 0, "minRestartIntervalSeconds": 0},
    )
    _wait(alerts, "VastInstanceTerminated", "resolved", "lost")
    assert cluster.status("vastinstances", "lost")["instanceId"] != lost


def test_loss_repaired_between_two_scrapes_still_alerts(
    cluster: Cluster, fake: FakeAdmin, alerts: Alerts
) -> None:
    first = _rent(
        cluster, "quick",
        restartPolicy="Always", restartGraceSeconds=0, minRestartIntervalSeconds=0,
    )
    fake.kill_instance(first)
    _wait(alerts, "VastInstanceTerminated", "firing", "quick")
    _wait(alerts, "VastInstanceTerminated", "resolved", "quick")
    status = cluster.status("vastinstances", "quick")
    assert status["phase"] == "Running"
    assert status["instanceId"] != first
    events = cluster.kubectl(
        "get", "events", "-n", NAMESPACE, "--field-selector",
        "involvedObject.kind=VastInstance,involvedObject.name=quick,reason=InstanceTerminated",
    )
    assert f"Instance {first} not found on Vast.ai" in events


def test_recreate_works_while_alertmanager_is_down(
    cluster: Cluster, fake: FakeAdmin, alerts: Alerts
) -> None:
    def alertmanagers(replicas: int) -> None:
        cluster.kubectl(
            "patch", "-n", MONITORING_NS, "alertmanager", "kps-kube-prometheus-stack-alertmanager",
            "--type=merge", "-p", json.dumps({"spec": {"replicas": replicas}}),
        )

    def running_alertmanagers() -> str:
        return cluster.kubectl(
            "get", "pods", "-n", MONITORING_NS, "-l", "app.kubernetes.io/name=alertmanager",
            "-o", "name",
        ).strip()

    paused = _rent(cluster, "spot")
    cluster.apply(
        {
            "apiVersion": "vast.ai/v1alpha1",
            "kind": "VastAlert",
            "metadata": {"name": "keepalive"},
            "spec": {
                "instanceRef": {"name": "spot"},
                "events": ["InstanceStopped"],
                "actions": {"recreate": True},
                "pollIntervalSeconds": 10,
            },
        }
    )
    wait_until(
        lambda: cluster.status("vastalerts", "keepalive").get("lastObservedInstanceId") == paused,
        what="alert observes the rental",
    )
    alertmanagers(0)
    try:
        wait_until(lambda: not running_alertmanagers(), what="Alertmanager stopped")
        fake.patch_instance(paused, actual_status="stopped")
        wait_until(
            lambda: cluster.status("vastinstances", "spot").get("instanceId") not in (None, paused),
            timeout=120, what="spot recreated",
        )
    finally:
        alertmanagers(1)
    assert paused not in [row["id"] for row in fake.instances()]
    assert cluster.status("vastinstances", "spot")["lastEvents"]["InstanceStopped"]


def test_unhealthy_worker_fires_and_resolves(
    cluster: Cluster, fake: FakeAdmin, alerts: Alerts
) -> None:
    rental = _rent(
        cluster, "sick", healthCheck=HEALTH_CHECK,
    )
    wait_until(
        lambda: cluster.status("vastinstances", "sick").get("workerHealthy"), what="healthy worker"
    )
    fake.patch_instance(rental, healthy=False)
    _wait(alerts, "VastWorkerUnhealthy", "firing", "sick")
    fake.patch_instance(rental, healthy=True)
    _wait(alerts, "VastWorkerUnhealthy", "resolved", "sick")


def test_low_credit_fires_and_resolves(
    cluster: Cluster, fake: FakeAdmin, alerts: Alerts
) -> None:
    _rent(cluster, "paid")
    fake.set_account(credit=0.5)
    try:
        alert = _wait(alerts, "VastCreditCritical", "firing")
        assert alert["labels"]["namespace"] == SYSTEM_NS
        assert "owner@example.com" not in json.dumps(alert)
    finally:
        fake.set_account(credit=1000.0)
    _wait(alerts, "VastCreditCritical", "resolved")


def test_spend_limit_fires_and_resolves(
    cluster: Cluster, fake: FakeAdmin, alerts: Alerts
) -> None:
    """The limit of the group; the one of the account uses the same path."""
    cluster.apply(template_cr("tmpl"), order_cr("order"))
    cluster.apply(_group_cr("pool", "order", "tmpl", 2, maxHourlyCostUSD=0.5))
    alert = _wait_any(alerts, "VastSpendLimitReached", "firing")
    child = alert["labels"]["vastinstance"]
    assert child.startswith("pool-")
    assert len(fake.instances()) == 1
    cluster.patch_spec("vastinstancegroups", "pool", {"maxHourlyCostUSD": 5})
    _wait(alerts, "VastSpendLimitReached", "resolved", child)
    assert len(fake.instances()) == 2


def test_operator_down_fires_and_resolves(cluster: Cluster, alerts: Alerts) -> None:
    def scale(replicas: int) -> None:
        cluster.kubectl(
            "scale", "-n", SYSTEM_NS, "deploy", "-l", "app.kubernetes.io/name=vastai-operator",
            f"--replicas={replicas}",
        )

    scale(0)
    try:
        alert = _wait(alerts, "VastOperatorDown", "firing")
        assert alert["labels"]["namespace"] == SYSTEM_NS
    finally:
        scale(2)
    _wait(alerts, "VastOperatorDown", "resolved")

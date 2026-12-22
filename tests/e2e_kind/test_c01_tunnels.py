"""C01 on kind: the tunnel process against fakevast and a fake Cloudflare.

Needs the cluster of test_p02_enrollment.py. Both processes run from the chart;
nothing here talks to Cloudflare or Vast.ai.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fakecloudflare import SECRET, TOKEN

from .harness import (
    CHART,
    HEALTH_CHECK,
    NAMESPACE,
    SYSTEM_NS,
    Cluster,
    FakeAdmin,
    instance_cr,
    order_cr,
    wait_until,
)
from .test_p02_enrollment import (
    OPERATOR,
    PKI_NS,
    REPOSITORY,
    _launch,
    _publish,
    _serving,
    prepare_pki,
    restart_service,
)

FAKE = Path(__file__).resolve().parents[1] / "fakecloudflare.py"
DEPLOYMENT = "vastop-vastai-operator-cloudflare"
CONTROLLER = f"system:serviceaccount:{SYSTEM_NS}:{DEPLOYMENT}"
ZONE = "example.com"
SETTINGS = {
    "enabled": True, "accountId": "a" * 32, "zoneId": "b" * 32, "zone": ZONE,
    "existingSecret": "cloudflare-token", "roles": {"media": {"port": 8000}},
}


def deploy_fake_cloudflare(cluster: Cluster) -> None:
    labels = {"app": "fakecloudflare"}
    container = {
        "name": "fake", "image": "vastop:e2e", "imagePullPolicy": "Never",
        "command": ["python", "/fake/fakecloudflare.py", "8080"], "args": [],
        "volumeMounts": [{"name": "code", "mountPath": "/fake"}],
        "readinessProbe": {"tcpSocket": {"port": 8080}, "periodSeconds": 1},
    }
    cluster.apply(
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "fakecloudflare"},
         "data": {"fakecloudflare.py": FAKE.read_text()}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "fakecloudflare"},
         "spec": {"selector": {"matchLabels": labels}, "strategy": {"type": "Recreate"},
                  "template": {"metadata": {"labels": labels}, "spec": {
                      "containers": [container],
                      "volumes": [{"name": "code", "configMap": {"name": "fakecloudflare"}}]}}}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "fakecloudflare"},
         "spec": {"selector": labels, "ports": [{"port": 8080}]}},
    )
    cluster.kubectl("rollout", "restart", "-n", NAMESPACE, "deploy/fakecloudflare")
    cluster.kubectl("rollout", "status", "-n", NAMESPACE, "deploy/fakecloudflare", "--timeout=90s")


def tunnel_values(cluster: Cluster, token: str = TOKEN, **settings: Any) -> dict[str, Any]:
    """The token's Secret and the chart values for the component."""
    cluster.kubectl("create", "namespace", SYSTEM_NS, check=False)
    cluster.apply(
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "cloudflare-token"},
         "data": {"CLOUDFLARE_API_TOKEN": base64.b64encode(token.encode()).decode()}},
        namespace=SYSTEM_NS,
    )
    return {"cloudflare": {**SETTINGS, **settings}}


class FakeCloudflareAdmin:
    def __init__(self, base: str) -> None:
        self._url = f"{base}/_admin/"

    def __call__(self, **change: Any) -> dict[str, Any]:
        request = urllib.request.Request(
            self._url, json.dumps(change).encode() if change else None)
        with urllib.request.urlopen(request, timeout=10) as answer:
            state: dict[str, Any] = json.loads(answer.read())
            return state

    def ready(self) -> bool:
        try:
            return bool(self())
        except OSError:
            return False


@pytest.fixture(scope="module")
def tunnels(cluster: Cluster, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    values = prepare_pki(cluster, tmp_path_factory.mktemp("pki"))
    deploy_fake_cloudflare(cluster)
    extra = [{"name": "VAST_CLOUDFLARE_API_URL",
              "value": f"http://fakecloudflare.{NAMESPACE}.svc:8080"}]
    cluster.install_operator(
        CHART, "vastop", "e2e",
        release_policy={
            "creatorIds": {"default": 1},
            "roles": {"media": {"images": [REPOSITORY], "enrollment": True}},
        },
        values=values | tunnel_values(cluster, extraEnv=extra, replicas=2),
    )
    restart_service(cluster)
    cluster.kubectl("rollout", "restart", "-n", SYSTEM_NS, f"deploy/{DEPLOYMENT}")
    cluster.kubectl("rollout", "status", "-n", SYSTEM_NS, f"deploy/{DEPLOYMENT}", "--timeout=120s")
    yield
    cluster.delete("vastinstances", "gpu")
    wait_until(lambda: not tunnel_objects(cluster), what="no VastTunnel is left")
    cluster.kubectl("delete", "deploy,svc,cm", "fakecloudflare", "-n", NAMESPACE, check=False)
    cluster.kubectl("delete", "secret", "cloudflare-token", "-n", SYSTEM_NS, check=False)
    cluster.kubectl("delete", "vastenrollments.vast.ai", "--all", "-n", PKI_NS, check=False)


@pytest.fixture
def cloudflare(cluster: Cluster, tunnels: None) -> Iterator[FakeCloudflareAdmin]:
    with cluster.port_forward("svc/fakecloudflare", 8080) as base:
        admin = FakeCloudflareAdmin(base)
        wait_until(admin.ready, timeout=30, what="fake Cloudflare port-forward")
        yield admin


def tunnel_objects(cluster: Cluster) -> list[dict[str, Any]]:
    out = cluster.kubectl("get", "vasttunnels.vast.ai", "-n", NAMESPACE, "-o", "json")
    found: list[dict[str, Any]] = json.loads(out)["items"]
    return found


def _tunnel(cluster: Cluster, rental: int, *phases: str) -> dict[str, Any]:
    """The VastTunnel of a rental, once it is in one of these phases."""
    found: dict[str, Any] = wait_until(
        lambda: next((o for o in tunnel_objects(cluster) if o["spec"]["rentalId"] == rental
                      and o.get("status", {}).get("phase") in phases), None),
        timeout=150, what=f"tunnel of rental {rental} is {phases}",
    )
    return found


def test_tunnel_follows_the_rental(
    cluster: Cluster, fake: FakeAdmin, cloudflare: FakeCloudflareAdmin
) -> None:
    for version in ("0.0.1", "0.0.2"):
        _publish(fake, version)
    # The first create is done, but its answer is lost.
    cloudflare(fault={"method": "POST", "path": "cfd_tunnel$", "lost": True})
    cloudflare(record={"name": f"www.{ZONE}", "type": "A", "content": "192.0.2.1"})
    worker = instance_cr("gpu", "unused", "offers", healthCheck=HEALTH_CHECK,
                         updateStrategy={"type": "BlueGreen"})
    worker["spec"]["templateRef"] = {"name": "media", "version": "0.0.1"}
    cluster.apply(order_cr("offers"), worker)

    first = _serving(cluster, "0.0.1")
    old = _tunnel(cluster, first, "Provisioned")
    env = _launch(fake, first)
    assert old["metadata"]["name"] == env["VASTOP_LAUNCH_ID"]
    assert old["spec"]["route"] == {
        "id": env["VASTOP_ROUTE_ID"], "hostname": env["VASTOP_ROUTE_HOSTNAME"]}
    state = cloudflare()
    (tunnel,) = state["tunnels"]
    assert tunnel["id"] == old["status"]["tunnelId"]
    assert f"{tunnel['name']}.{ZONE}" == env["VASTOP_ROUTE_HOSTNAME"]
    assert [r["name"] for r in state["records"]] == [f"www.{ZONE}", env["VASTOP_ROUTE_HOSTNAME"]]
    assert state["calls"].count(f"POST /accounts/{'a' * 32}/cfd_tunnel") == 1

    cloudflare(tunnel={"id": tunnel["id"], "status": "healthy"})
    _tunnel(cluster, first, "Connected")
    _check_api_rules(cluster, old)

    # A new release gets a tunnel of its own; the old one goes although a
    # connector is attached and the first attempt fails.
    cloudflare(fault={"method": "DELETE", "path": "connections$", "status": 500})
    cluster.patch_spec("vastinstances", "gpu", {"templateRef": {"version": "0.0.2"}})
    second = _serving(cluster, "0.0.2")
    new = _tunnel(cluster, second, "Provisioned")
    assert new["spec"]["route"] != old["spec"]["route"]
    wait_until(lambda: len(tunnel_objects(cluster)) == 1, timeout=120, what="old tunnel is gone")
    assert [t["id"] for t in cloudflare()["tunnels"]] == [new["status"]["tunnelId"]]

    # The active process dies; the standby takes over and does not repeat anything.
    posts = [c for c in cloudflare()["calls"] if c.startswith("POST")]
    _kill_leader(cluster)
    before = new["status"]["lastCheckTime"]
    wait_until(lambda: tunnel_objects(cluster)[0]["status"]["lastCheckTime"] != before,
               timeout=180, what="the standby checks the tunnel")
    assert [c for c in cloudflare()["calls"] if c.startswith("POST")] == posts

    started = time.monotonic()
    cluster.delete("vastinstances", "gpu")
    print(f"VastInstance deleted in {time.monotonic() - started:.0f}s")
    wait_until(lambda: not tunnel_objects(cluster), timeout=120, what="tunnel is cleaned up")
    state = cloudflare()
    assert state["tunnels"] == []
    assert [r["name"] for r in state["records"]] == [f"www.{ZONE}"]

    logs = cluster.kubectl("logs", "-n", SYSTEM_NS, f"deploy/{DEPLOYMENT}", "--all-pods=true",
                           "--tail=2000")
    assert "Traceback" not in logs, logs[-4000:]
    for secret in (SECRET, TOKEN):
        assert secret not in logs


def test_broken_cloudflare_does_not_hold_up_the_rental(
    cluster: Cluster, fake: FakeAdmin, cloudflare: FakeCloudflareAdmin
) -> None:
    _publish(fake, "0.0.1")
    cloudflare(fault={"method": "GET", "path": "", "status": 503, "times": 6})
    worker = instance_cr("gpu", "unused", "offers", healthCheck=HEALTH_CHECK)
    worker["spec"]["templateRef"] = {"name": "media", "version": "0.0.1"}
    cluster.apply(order_cr("offers"), worker)
    rental = _serving(cluster, "0.0.1")
    _tunnel(cluster, rental, "Pending")
    cluster.delete("vastinstances", "gpu")
    assert rental not in [i["id"] for i in fake.instances()]
    wait_until(lambda: not tunnel_objects(cluster), timeout=180, what="tunnel is cleaned up")
    assert cloudflare()["tunnels"] == []


def test_handmade_tunnel_has_no_effect(
    cluster: Cluster, cloudflare: FakeCloudflareAdmin
) -> None:
    calls = [c for c in cloudflare()["calls"] if "dns_records" in c]
    route = {"id": "00000000-0000-4000-8000-000000000000", "hostname": f"www.{ZONE}"}
    cluster.apply({
        "apiVersion": "vast.ai/v1alpha1", "kind": "VastTunnel", "metadata": {"name": "handmade"},
        "spec": {"instance": {"name": "x", "uid": "y"}, "rentalId": 1, "generation": 1,
                 "role": "media", "route": route},
    })
    try:
        _tunnel(cluster, 1, "Failed")
    finally:
        cluster.delete("vasttunnels", "handmade")
    assert [c for c in cloudflare()["calls"] if "dns_records" in c] == calls


def _kill_leader(cluster: Cluster) -> None:
    lease = json.loads(cluster.kubectl("get", "lease", DEPLOYMENT, "-n", SYSTEM_NS, "-o", "json"))
    pods = cluster.kubectl("get", "pods", "-n", SYSTEM_NS, "-o", "name", "-l",
                           "app.kubernetes.io/name=vastai-cloudflare").split()
    (leader,) = [p for p in pods if p.split("/")[1] in lease["spec"]["holderIdentity"]]
    cluster.kubectl("delete", leader, "-n", SYSTEM_NS, "--grace-period=0", "--force")


def _check_api_rules(cluster: Cluster, tunnel: dict[str, Any]) -> None:
    """What only a real API server can say: immutable fields and RBAC."""
    name = tunnel["metadata"]["name"]
    for change in ({"rentalId": 1}, {"route": {"hostname": f"www.{ZONE}"}}):
        cluster.kubectl("patch", "vasttunnels.vast.ai", name, "-n", NAMESPACE, "--type=merge",
                        "-p", json.dumps({"spec": change}), check=False)
        assert (cluster.get("vasttunnels", name) or {})["spec"] == tunnel["spec"]
    for change in ({"route": {"hostname": f"www.{ZONE}"}}, {"route": None}):
        cluster.kubectl("patch", "vastenrollments.vast.ai", name, "-n", PKI_NS, "--type=merge",
                        "-p", json.dumps({"spec": change}), check=False)
        record = cluster.get("vastenrollments", name, PKI_NS) or {}
        assert record["spec"]["route"] == tunnel["spec"]["route"]

    def _can(who: str, verb: str, what: str, namespace: str = NAMESPACE, *extra: str) -> bool:
        answer = cluster.kubectl("auth", "can-i", verb, what, "-n", namespace, "--as", who,
                                 *extra, check=False)
        return answer.strip().endswith("yes")

    assert not _can(OPERATOR, "patch", "vasttunnels.vast.ai")
    assert not _can(OPERATOR, "patch", "vasttunnels.vast.ai", NAMESPACE, "--subresource=status")
    assert not _can(OPERATOR, "get", "secrets", SYSTEM_NS)
    assert not _can(CONTROLLER, "create", "vasttunnels.vast.ai")
    assert not _can(CONTROLLER, "get", "secrets")
    assert not _can(CONTROLLER, "get", "vastinstances.vast.ai")
    assert not _can(CONTROLLER, "list", "vastenrollments.vast.ai", PKI_NS)

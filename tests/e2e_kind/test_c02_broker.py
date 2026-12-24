"""C02 on kind: two broker replicas between a rental and a fake Cloudflare.

Needs the cluster of test_p02_enrollment.py. The test plays the agent: it has the
worker certificate from cert-manager and asks for the connector token over mTLS.
"""

from __future__ import annotations

import base64
import http.client
import json
import ssl
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.fakecloudflare import SECRET, TOKEN, connector_token
from tests.pki import write_key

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
from .test_c01_tunnels import (
    FakeCloudflareAdmin,
    _tunnel,
    deploy_fake_cloudflare,
    tunnel_objects,
    tunnel_values,
)
from .test_p02_enrollment import DEPLOYMENT as ENROLLMENT
from .test_p02_enrollment import (
    PKI_NS,
    REPOSITORY,
    Agent,
    _can,
    _launch,
    _publish,
    _record,
    _serving,
    prepare_pki,
    restart_service,
)

DEPLOYMENT = "vastop-vastai-operator-broker"
BROKER = f"system:serviceaccount:{PKI_NS}:{DEPLOYMENT}"
URL = "https://broker.example.com"
LAUNCHES = "vastconnectorlaunches.vast.ai"
SPACING = 5.2  # a replica asks Cloudflare once in 5 seconds per rental


def restart_broker(cluster: Cluster) -> None:
    cluster.kubectl("rollout", "restart", f"deploy/{DEPLOYMENT}", "-n", PKI_NS)
    cluster.kubectl("rollout", "status", f"deploy/{DEPLOYMENT}", "-n", PKI_NS, "--timeout=120s")


@pytest.fixture(scope="module")
def folder(cluster: Cluster, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    path = tmp_path_factory.mktemp("pki")
    values = prepare_pki(cluster, path)
    deploy_fake_cloudflare(cluster)
    extra = [{"name": "VAST_CLOUDFLARE_API_URL",
              "value": f"http://fakecloudflare.{NAMESPACE}.svc:8080"}]
    encoded = base64.b64encode(TOKEN.encode()).decode()
    cluster.apply(
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "broker-token"},
         "data": {"CLOUDFLARE_API_TOKEN": encoded}}, namespace=PKI_NS)
    broker = {"enabled": True, "url": URL, "existingSecret": "broker-token",
              "tlsSecretName": "enrollment-tls", "extraEnv": extra}
    cluster.install_operator(
        CHART, "vastop", "e2e",
        release_policy={
            "creatorIds": {"default": 1},
            "roles": {"media": {"images": [REPOSITORY], "enrollment": True}},
        },
        values=values | tunnel_values(cluster, extraEnv=extra, broker=broker),
    )
    restart_service(cluster)
    restart_broker(cluster)
    yield path
    cluster.delete("vastinstances", "gpu")
    wait_until(lambda: not tunnel_objects(cluster), what="no VastTunnel is left")
    cluster.kubectl("delete", "deploy,svc,cm", "fakecloudflare", "-n", NAMESPACE, check=False)
    cluster.kubectl("delete", "secret", "cloudflare-token", "-n", SYSTEM_NS, check=False)
    cluster.kubectl("delete", "secret", "broker-token", "-n", PKI_NS, check=False)


def _start(base: str, agent: Agent, launch: str, worker: str = "") -> tuple[int, dict[str, Any]]:
    context = ssl.create_default_context(cafile=str(agent.folder / "server-ca.crt"))
    context.load_cert_chain(agent.folder / "worker.crt", agent.folder / "worker.key")
    port = urlsplit(base).port or 0
    connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=90)
    try:
        body = {"workerId": worker or agent.launch_id, "launchId": launch}
        connection.request("POST", "/v1/connector/start", json.dumps(body))
        answer = connection.getresponse()
        assert answer.headers["Cache-Control"] == "no-store"
        return answer.status, json.loads(answer.read())
    finally:
        connection.close()


def _pods(cluster: Cluster) -> list[str]:
    found = json.loads(cluster.kubectl(
        "get", "pods", "-n", PKI_NS, "-l", "app.kubernetes.io/name=vastai-broker", "-o", "json"))
    return [f"pod/{p['metadata']['name']}" for p in found["items"]
            if not p["metadata"].get("deletionTimestamp")]


def _launches(cluster: Cluster) -> list[dict[str, Any]]:
    out = cluster.kubectl("get", LAUNCHES, "-n", PKI_NS, "-o", "json")
    found: list[dict[str, Any]] = json.loads(out)["items"]
    return found


def test_connector_token(cluster: Cluster, fake: FakeAdmin, folder: Path) -> None:
    for version in ("0.0.1", "0.0.2"):
        _publish(fake, version)
    worker = instance_cr("gpu", "unused", "offers", healthCheck=HEALTH_CHECK,
                         updateStrategy={"type": "BlueGreen"})
    worker["spec"]["templateRef"] = {"name": "media", "version": "0.0.1"}
    cluster.apply(order_cr("offers"), worker)
    rental = _serving(cluster, "0.0.1")
    env = _launch(fake, rental)
    assert env["VASTOP_CONNECTOR_URL"] == URL
    with cluster.port_forward(f"svc/{ENROLLMENT}", 443, PKI_NS) as base:
        agent = Agent(folder, base, env["VASTOP_LAUNCH_ID"], env["VASTOP_ENROLLMENT_TOKEN"])
        wait_until(lambda: _record(cluster, agent.launch_id)["spec"].get("rentalId"),
                   what="the rental is confirmed")
        agent.enroll()
    write_key(folder / "worker.key", agent.key)
    (folder / "worker.crt").write_text(agent.certificate)

    # No connector is attached: the phase is Provisioned and not Connected.
    tunnel_id = _tunnel(cluster, rental, "Provisioned")["status"]["tunnelId"]
    expected = {"tunnelId": tunnel_id, "token": connector_token(tunnel_id)}
    first = str(uuid.uuid4())
    with cluster.port_forward(_pods(cluster)[0], 8443, PKI_NS) as base:
        wait_until(lambda: _reachable(base, agent), timeout=30, what="broker port-forward")
        assert _start(base, agent, first) == (200, expected)
        assert _start(base, agent, first)[0] == 409
        _check_failures(cluster, base, agent)

    restart_broker(cluster)
    one, two = _pods(cluster)
    with (cluster.port_forward(one, 8443, PKI_NS) as left,
          cluster.port_forward(two, 8443, PKI_NS) as right):
        for base in (left, right):
            wait_until(lambda b=base: _reachable(b, agent), timeout=30, what="port-forward")
            assert _start(base, agent, first)[0] == 409, "a restart forgets nothing"
        _check_race(left, right, agent, expected)
        assert len(_launches(cluster)) == 4
        time.sleep(SPACING)
        assert _start(left, agent, str(uuid.uuid4()))[0] == 200
        time.sleep(SPACING)
        assert _start(right, agent, str(uuid.uuid4()))[0] == 429, "five in ten minutes"
        _check_api_rules(cluster)

        # Another release: a new rental with a tunnel of its own; the old one is revoked.
        cluster.patch_spec("vastinstances", "gpu", {"templateRef": {"version": "0.0.2"}})
        second = _serving(cluster, "0.0.2")
        _tunnel(cluster, second, "Provisioned")
        newer = _launch(fake, second)["VASTOP_LAUNCH_ID"]
        assert _start(left, agent, str(uuid.uuid4()), newer)[0] == 403
        wait_until(lambda: _record(cluster, agent.launch_id)["spec"].get("revokedAt"),
                   what="the first rental is revoked")
        assert _start(left, agent, str(uuid.uuid4()))[0] == 403

    _check_no_leaks(cluster, tunnel_id)
    cluster.delete("vastinstances", "gpu")
    wait_until(lambda: not _launches(cluster), timeout=90, what="launches go with the record")


def _reachable(base: str, agent: Agent) -> bool:
    try:
        return _start(base, agent, "x")[0] == 400
    except OSError:
        return False


def _check_failures(cluster: Cluster, base: str, agent: Agent) -> None:
    """403, 429 and a timeout: safe answers, and nothing is spent."""
    before = len(_launches(cluster))
    with cluster.port_forward("svc/fakecloudflare", 8080) as admin_base:
        admin = FakeCloudflareAdmin(admin_base)
        wait_until(admin.ready, timeout=30, what="fake Cloudflare port-forward")
        launch = str(uuid.uuid4())
        for fault, code in (
            ({"status": 403}, 502), ({"status": 429, "headers": {"Retry-After": "1"}}, 503),
            ({"delay": 10}, 504),
        ):
            time.sleep(SPACING)
            admin(fault={"method": "GET", "path": "/token$", **fault})
            status, answer = _start(base, agent, launch)
            assert (status, list(answer)) == (code, ["message"])
    assert len(_launches(cluster)) == before
    time.sleep(SPACING)
    assert _start(base, agent, launch)[0] == 200


def _check_race(left: str, right: str, agent: Agent, expected: dict[str, Any]) -> None:
    for _ in range(2):
        launch = str(uuid.uuid4())
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda b, i=launch: _start(b, agent, i), (left, right)))
        assert sorted(code for code, _ in replies) == [200, 409]
        assert [answer for code, answer in replies if code == 200] == [expected]
        time.sleep(SPACING)


def _check_api_rules(cluster: Cluster) -> None:
    """What only a real API server can say: immutable fields and RBAC."""
    name = _launches(cluster)[0]["metadata"]["name"]
    cluster.kubectl("patch", LAUNCHES, name, "-n", PKI_NS, "--type=merge",
                    "-p", '{"spec": {"rentalId": 1}}', check=False)
    assert _launches(cluster)[0]["spec"]["rentalId"] != 1
    assert _can(cluster, BROKER, "create", LAUNCHES)
    for verb, what, *extra in (
        ("delete", LAUNCHES), ("patch", LAUNCHES), ("update", LAUNCHES),
        ("get", "secrets"), ("list", "secrets"), ("list", "vastenrollments.vast.ai"),
        ("patch", "vastenrollments.vast.ai"), ("list", "vasttunnels.vast.ai"),
        ("patch", "vasttunnels.vast.ai", "--subresource=status"),
        ("create", "certificaterequests.cert-manager.io"), ("create", "events"),
    ):
        assert not _can(cluster, BROKER, verb, what, *extra), (verb, what)


def _check_no_leaks(cluster: Cluster, tunnel_id: str) -> None:
    kinds = f"{LAUNCHES},vasttunnels.vast.ai,vastenrollments.vast.ai,vastinstances.vast.ai,events"
    seen = cluster.kubectl("get", kinds, "-A", "-o", "json") + cluster.operator_logs(2000)
    for namespace, name in (
        (PKI_NS, DEPLOYMENT), (PKI_NS, ENROLLMENT),
        (SYSTEM_NS, "vastop-vastai-operator-cloudflare"),
    ):
        seen += cluster.kubectl(
            "logs", "-n", namespace, f"deploy/{name}", "--all-pods=true", "--tail=2000")
    assert "gave the connector token" in seen
    assert "Traceback" not in seen
    for secret in (SECRET, TOKEN, connector_token(tunnel_id)[-40:]):
        assert secret not in seen

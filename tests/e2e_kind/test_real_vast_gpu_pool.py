"""A group of real Vast.ai workers with versions and certificates. COSTS MONEY.

    VASTOP_E2E_KIND=kind-vastop-test VASTOP_REAL_VAST=1 \\
        uv run pytest tests/e2e_kind/test_real_vast_gpu_pool.py -v -s

Two replicas on different hosts move from 0.0.1 to 0.0.2 one at a time (at most
three rentals at once). Every rental gets a certificate from the real
cert-manager in kind; see test_p02_enrollment.py for what the cluster needs. The
enrollment service has no public address, so the test plays the agent with the
token Vast.ai reports for the rental. The worker answers /healthz with the digest
of the token it was started with: the env did reach the container.

Every rental also gets a VastTunnel. Cloudflare is the fake one here; see
tests/test_real_cloudflare.py for the real API.
"""

from __future__ import annotations

import base64
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from .harness import CHART, NAMESPACE, Cluster, wait_until
from .test_c01_tunnels import (
    FakeCloudflareAdmin,
    deploy_fake_cloudflare,
    tunnel_objects,
    tunnel_values,
)
from .test_p02_enrollment import (
    DEPLOYMENT,
    PKI_NS,
    Agent,
    _domain,
    _names,
    _record,
    prepare_pki,
    restart_service,
)
from .test_real_vast import SECRET, _ours, account_env, pytestmark, real  # noqa: F401
from .test_real_vast_ubuntu import (
    BLUE_GREEN,
    GROUP_KIND,
    HEALTH_CHECK,
    HEALTH_SERVER,
    ONSTART,
    SELF_HEALING,
    _healthy,
    _order,
)
from .test_real_vast_versions import REPOSITORY, _publish

NAME = "vastop-e2e-pool"
CHILDREN = ("pool-0", "pool-1")


def _encoded(script: str) -> str:
    return base64.b64encode(script.encode()).decode()


SERVER = HEALTH_SERVER.replace(
    "{socket.gethostname()}",
    "{hashlib.sha256(os.environ.get('VASTOP_ENROLLMENT_TOKEN', '').encode()).hexdigest()}",
).replace("import http.server,", "import hashlib, http.server,")
POOL_ONSTART = ONSTART.replace(_encoded(HEALTH_SERVER), _encoded(SERVER))


@pytest.fixture(scope="module")
def pool(
    cluster: Cluster, real: dict[str, Any],  # noqa: F811
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    sdk = real["sdk"]
    folder = tmp_path_factory.mktemp("pki")
    values = prepare_pki(cluster, folder)
    owner = sdk.client.get("/users/current/").json()["id"]
    deploy_fake_cloudflare(cluster)
    values |= tunnel_values(cluster, roles={NAME: {"port": 8000}}, extraEnv=[
        {"name": "VAST_CLOUDFLARE_API_URL",
         "value": f"http://fakecloudflare.{NAMESPACE}.svc:8080"}])
    cluster.install_operator(
        CHART, "vastop", "e2e", api_key_secret=SECRET,
        config={"syncIntervalSeconds": 15, "healthProbeIntervalSeconds": 10,
                "orderRefreshSeconds": 120, "templateMode": "preserve"},
        release_policy={
            "accountEnv": account_env(sdk),
            "creatorIds": {"default": owner},
            "roles": {NAME: {"images": [REPOSITORY], "enrollment": True}},
        },
        values=values,
    )
    restart_service(cluster)
    published: list[dict[str, Any]] = []
    try:
        for version in ("0.0.1", "0.0.2"):
            published.append(_publish(sdk, version, NAME, POOL_ONSTART))
        yield folder
    finally:
        # Rentals first; the fixture `real` checks the rest of the account.
        cluster.delete("vastinstancegroups", "pool")
        for child in CHILDREN:
            cluster.delete("vastinstances", child)
        for template in published:
            sdk.delete_template(template_id=template["id"])


def _row(real: dict[str, Any], rental: int) -> dict[str, Any]:  # noqa: F811
    found: dict[str, Any] = next(r for r in real["sdk"].show_instances() if r["id"] == rental)
    return found


def _agent(
    cluster: Cluster, real: dict[str, Any], folder: Path, base: str,  # noqa: F811
    status: dict[str, Any], version: str,
) -> Agent:
    """The agent of a rental, after checking what runs there and on which record."""
    rental = int(status["instanceId"])
    row = _row(real, rental)
    env = dict(row["extra_env"])
    launch_id = row["label"].rsplit("/", 1)[-1]
    assert env["VASTOP_LAUNCH_ID"] == launch_id
    address = f"http://{status['publicIp']}:{status['healthExternalPort']}/healthz"
    with urllib.request.urlopen(address, timeout=15) as answer:
        body = answer.read().decode().split()
    spec = _record(cluster, launch_id)["spec"]
    assert body[1:] == [f"v{version}", spec["tokenDigest"].removeprefix("sha256:")]
    assert spec["version"] == version
    assert spec["templateHash"] == row["template_hash_id"]

    route = {"id": env["VASTOP_ROUTE_ID"], "hostname": env["VASTOP_ROUTE_HOSTNAME"]}
    tunnel = wait_until(
        lambda: next((t for t in tunnel_objects(cluster) if t["spec"]["rentalId"] == rental
                      and t.get("status", {}).get("phase") == "Provisioned"), None),
        what=f"the tunnel of rental {rental}")
    assert tunnel["metadata"]["name"] == launch_id
    assert tunnel["spec"]["route"] == spec["route"] == route

    agent = Agent(folder, base, launch_id, env["VASTOP_ENROLLMENT_TOKEN"])
    certificate = agent.enroll()
    assert [n.value for n in _names(certificate)] == [
        f"spiffe://{_domain(cluster)}/worker/{rental}/{spec['generation']}"]
    print(f"rental {rental}: {version}, generation {spec['generation']}, certificate issued")
    return agent


def _serving(cluster: Cluster, real: dict[str, Any], version: str) -> Any:  # noqa: F811
    states = [_healthy(cluster, real, child) for child in CHILDREN]
    done = all(
        s and s["templateBinding"]["version"] == version and not s.get("rolloverInstanceId")
        for s in states
    )
    return states if done else None


def test_real_pool(cluster: Cluster, real: dict[str, Any], pool: Path) -> None:  # noqa: F811
    sdk = real["sdk"]
    cluster.apply(_order("pool-o", spreadBy=["hostId", "machineId"]), {
        **GROUP_KIND, "metadata": {"name": "pool"},
        "spec": {
            "replicas": 2, "maxSurge": 1, "orderRef": {"name": "pool-o"},
            "templateRef": {"name": NAME, "version": "0.0.1"},
            "instanceTemplate": {
                "healthCheck": HEALTH_CHECK, "updateStrategy": BLUE_GREEN, **SELF_HEALING,
            },
        },
    })
    start = time.monotonic()
    blues = wait_until(
        lambda: _serving(cluster, real, "0.0.1"), timeout=1800, interval=10, what="0.0.1 healthy")
    print(f"\n0.0.1 healthy on 2 replicas after {time.monotonic() - start:.0f}s")
    assert len({s["hostId"] for s in blues}) == 2
    with cluster.port_forward(f"svc/{DEPLOYMENT}", 443, PKI_NS) as base:
        old = [_agent(cluster, real, pool, base, s, "0.0.1") for s in blues]
        assert [agent.renew()[0] for agent in old] == [200, 200]

    cluster.patch_spec(
        "vastinstancegroups", "pool", {"templateRef": {"name": NAME, "version": "0.0.2"}})
    start, peak = time.monotonic(), 0
    greens = None
    while greens is None:
        assert time.monotonic() - start < 3000, "the group did not finish the update"
        peak = max(peak, sum(1 for child in CHILDREN if len(_ours(cluster, child)) == 2))
        time.sleep(5)
        greens = _serving(cluster, real, "0.0.2")
    print(f"0.0.2 on both after {time.monotonic() - start:.0f}s, peak surge {peak}")
    assert peak == 1
    assert len({s["hostId"] for s in greens}) == 2
    live = {row["id"] for row in sdk.show_instances()}
    assert not live & {int(s["instanceId"]) for s in blues}
    wait_until(
        lambda: cluster.status("vastinstancegroups", "pool").get("phase") == "Ready",
        what="the group is Ready",
    )

    with cluster.port_forward(f"svc/{DEPLOYMENT}", 443, PKI_NS) as base:
        for agent in old:
            agent.base = base
            assert _record(cluster, agent.launch_id)["spec"]["revokedAt"]
            assert agent.renew()[0] == 403
        new = [_agent(cluster, real, pool, base, s, "0.0.2") for s in greens]
    with cluster.port_forward("svc/fakecloudflare", 8080) as base:
        cloudflare = FakeCloudflareAdmin(base)
        wait_until(cloudflare.ready, what="fake Cloudflare port-forward")
        wait_until(lambda: len(cloudflare()["tunnels"]) == 2, what="only the new tunnels are left")
        assert len(cloudflare()["records"]) == 2

    logs = cluster.operator_logs(5000) + cluster.kubectl(
        "logs", "-n", PKI_NS, f"deploy/{DEPLOYMENT}", "--all-pods=true", "--tail=5000")
    assert not any(agent.token in logs for agent in old + new)

    cluster.delete("vastinstancegroups", "pool")
    rentals = {int(s["instanceId"]) for s in greens}
    wait_until(
        lambda: not rentals & {row["id"] for row in sdk.show_instances()},
        timeout=240, what="the rentals are gone",
    )
    wait_until(
        lambda: not any(_record(cluster, agent.launch_id) for agent in old + new),
        what="the records are gone",
    )
    wait_until(lambda: not tunnel_objects(cluster), what="the tunnels are gone")
    print("group, rentals, identities and tunnels are gone")

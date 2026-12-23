"""One rental through its whole life, on real Vast.ai and real Cloudflare. COSTS MONEY.

    VASTOP_E2E_KIND=kind-vastop-test VASTOP_REAL_VAST=1 \\
    VASTOP_REAL_CLOUDFLARE=settings.json CLOUDFLARE_API_TOKEN_FILE=token \\
    VASTOP_TEMPLATE_PUBLISHER=<checkout with ops/vast_templates> \\
        uv run pytest tests/e2e_kind/test_real_vast_flow.py -v -s

Needs the cluster of test_p02_enrollment.py with kube-prometheus-stack as in
test_alertmanager.py, and the settings of tests/test_real_cloudflare.py.

Worker: the CI publisher registers a template; the operator finds it by version
and rents; the GPU computes while the health check goes on; the agent inside the
rental trades its one-time token for a certificate and renews it; cloudflared
inside the rental connects the tunnel. Then the worker process is killed: the
alert has to arrive, VastAlert has to replace the rental, the alert has to
resolve, and the old identity and tunnel have to go.

Spot, at the same time: a bid rental is replaced before its expiry, then loses
its bid; the alert has to arrive and VastAlert has to rent again.

The enrollment service has no public address: SSH forwards a port of the rental
to it. Everything the test made is deleted, also after a failure.
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from cryptography import x509

from vastai_operator.cloudflare.api import CloudflareApi
from vastai_operator.cloudflare.settings import CloudflareSettings

from .harness import CHART, SYSTEM_NS, Cluster, instance_cr, order_cr, wait_until
from .test_alertmanager import METRICS, Alerts, _deploy_monitoring
from .test_c01_tunnels import tunnel_objects
from .test_p02_enrollment import (
    DEPLOYMENT,
    PKI_NS,
    _domain,
    _names,
    _record,
    prepare_pki,
    restart_service,
)
from .test_real_vast import KEY_FILE, MAX_PRICE, SECRET, _ours, account_env, real  # noqa: F401
from .test_real_vast_ubuntu import _healthy

SETTINGS_FILE = os.environ.get("VASTOP_REAL_CLOUDFLARE", "")
PUBLISHER = os.environ.get("VASTOP_TEMPLATE_PUBLISHER", "")
pytestmark = pytest.mark.skipif(
    os.environ.get("VASTOP_REAL_VAST") != "1" or not (SETTINGS_FILE and PUBLISHER),
    reason="needs VASTOP_REAL_VAST=1, VASTOP_REAL_CLOUDFLARE and VASTOP_TEMPLATE_PUBLISHER",
)

HERE = Path(__file__).parent
WORKER, SPOT = "vastop-flow-worker", "vastop-flow-spot"
# The publisher takes the version of the templates from the tag of the image, so
# this must be a public Ubuntu image with a vX.Y.Z tag.
VERSION = "1.49.0"
REPOSITORY = "mcr.microsoft.com/playwright/python"
AGENT_PORT = 18443
CLOUDFLARED = (
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
)
HEALTH_CHECK = {"port": 8080, "path": "/healthz", "initialDelaySeconds": 60,
                "intervalSeconds": 10, "failureThreshold": 3, "timeoutSeconds": 5}
ONSTART = [
    "export DEBIAN_FRONTEND=noninteractive",
    "(apt-get update -qq && apt-get install -y -qq python3 curl openssl ca-certificates)"
    " >/var/log/install.log 2>&1",
    "echo "
    + base64.b64encode(gzip.compress((HERE / "gpu_worker.py").read_bytes(), 9)).decode()
    + " | base64 -d | gunzip > /root/gpu_worker.py",
    "nohup python3 /root/gpu_worker.py >/var/log/worker.log 2>&1 &",
]


def _say(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


# Set-up


def _publisher(folder: Path, owner: int, *args: str) -> list[dict[str, Any]]:
    """Runs the CI publisher on a copy, so that it sees only the test's file."""
    shutil.copytree(Path(PUBLISHER) / "ops/vast_templates", folder / "ops/vast_templates",
                    dirs_exist_ok=True)
    (folder / "Dockerfile.flow").touch()
    # JSON is valid YAML.
    (folder / "template.flow.yaml").write_text(json.dumps({
        "image": REPOSITORY,
        "defaults": {"diskGB": 16, "ports": [8080], "env": {"RELEASE": VERSION},
                     "onstart": "\n".join([*ONSTART, ""])},
        "templates": {name: {} for name in (WORKER, SPOT)},
    }))
    done = subprocess.run(
        [sys.executable, "-m", "ops.vast_templates.publish", "publish",
         "--dockerfile", "Dockerfile.flow", "--tag", f"v{VERSION}", *args],
        cwd=folder, capture_output=True, text=True, check=False,
        env={"PATH": os.environ["PATH"], "VAST_API_KEY": KEY_FILE.read_text().strip(),
             "VAST_CREATOR_ID": str(owner), "VAST_REGISTRY_USER": "unused",
             "VAST_REGISTRY_PASSWORD": "unused"})
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


class Tunnels:
    """What the test itself reads from Cloudflare."""

    def __init__(self) -> None:
        settings = CloudflareSettings.from_json(Path(SETTINGS_FILE).read_text())
        assert settings is not None
        self.settings = settings
        self.token = Path(os.environ["CLOUDFLARE_API_TOKEN_FILE"]).read_text().strip()
        self.api = CloudflareApi(self.token, "https://api.cloudflare.com/client/v4", lambda: None)

    def ids(self) -> set[str]:
        return {tunnel.id for tunnel in self.api.list_tunnels(self.settings.account_id)}

    def connector_token(self, tunnel_id: str) -> str:
        answer = httpx.get(
            f"https://api.cloudflare.com/client/v4/accounts/{self.settings.account_id}"
            f"/cfd_tunnel/{tunnel_id}/token",
            headers={"Authorization": f"Bearer {self.token}"}, timeout=20)
        answer.raise_for_status()
        return str(answer.json()["result"])


@pytest.fixture(scope="module")
def flow(
    cluster: Cluster, real: dict[str, Any],  # noqa: F811
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[dict[str, Any]]:
    sdk = real["sdk"]
    owner = sdk.client.get("/users/current/").json()["id"]
    tunnels = Tunnels()
    before = tunnels.ids()
    folder = tmp_path_factory.mktemp("flow")
    values = prepare_pki(cluster, folder)
    values["enrollment"]["url"] = f"https://127.0.0.1:{AGENT_PORT}"
    settings = tunnels.settings
    cluster.apply(
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "cloudflare-token"},
         "stringData": {"CLOUDFLARE_API_TOKEN": tunnels.token}}, namespace=SYSTEM_NS)
    values["cloudflare"] = {
        "enabled": True, "accountId": settings.account_id, "zoneId": settings.zone_id,
        "zone": settings.zone, "existingSecret": "cloudflare-token",
        "roles": {WORKER: {"port": 8080}},
    }
    _deploy_monitoring(cluster)
    cluster.install_operator(
        CHART, "vastop", "e2e", api_key_secret=SECRET, metrics=METRICS,
        config={"syncIntervalSeconds": 15, "healthProbeIntervalSeconds": 10,
                "orderRefreshSeconds": 60, "templateMode": "preserve"},
        release_policy={
            "accountEnv": account_env(sdk), "creatorIds": {"default": owner},
            "roles": {WORKER: {"images": [REPOSITORY], "enrollment": True},
                      SPOT: {"images": [REPOSITORY]}},
        },
        values=values,
    )
    restart_service(cluster)
    published: list[dict[str, Any]] = []
    try:
        published = _publisher(folder, owner)
        assert [p["action"] for p in published] == ["created", "created"]
        assert [p["action"] for p in _publisher(folder, owner)] == ["unchanged", "unchanged"]
        _say(f"published {[p['template'] for p in published]}")
        with cluster.port_forward("svc/alert-recorder", 8080) as base:
            yield {"folder": folder, "tunnels": tunnels, "alerts": _reader(base)}
    finally:
        # Rentals first; the fixture `real` checks the rest of the account.
        for name in ("worker", "spot"):
            cluster.delete("vastalerts", name)
            cluster.delete("vastinstances", name)
        for template in published:
            sdk.delete_template(template_id=template["id"])
        wait_until(lambda: not tunnel_objects(cluster), timeout=240, what="no VastTunnel is left")
        cluster.kubectl("delete", "secret", "cloudflare-token", "-n", SYSTEM_NS, check=False)
        assert tunnels.ids() == before, "the other tunnels are untouched and ours are gone"
        _say("rentals, templates and tunnels are gone")


def _reader(base: str) -> Alerts:
    def read() -> list[dict[str, Any]]:
        try:
            with urllib.request.urlopen(base, timeout=5) as answer:
                found: list[dict[str, Any]] = json.loads(answer.read())
                return found
        except OSError:
            return []

    return read


# Inside the rental


@contextlib.contextmanager
def _ssh(
    real: dict[str, Any], folder: Path, rental: int, forward: str = "",  # noqa: F811
) -> Iterator[Any]:
    """Runs scripts in the rental with a key that only this rental gets."""
    key = folder / f"ssh-{rental}"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vastop-e2e",
                        "-f", str(key)], check=True)
        real["sdk"].attach_ssh(rental, key.with_suffix(".pub").read_text().strip())
    row = next(r for r in real["sdk"].show_instances() if r["id"] == rental)
    command = ["ssh", "-F", "/dev/null", "-i", str(key), "-p", str(row["ssh_port"]),
               "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={folder}/known",
               "-o", "ConnectTimeout=15", "-o", "LogLevel=ERROR",
               *(["-o", "ExitOnForwardFailure=yes", "-R", forward] if forward else []),
               f"root@{row['ssh_host']}"]

    def run(program: str, script: str, timeout: float = 180) -> str:
        done = subprocess.run([*command, program], input=script, capture_output=True,
                              text=True, timeout=timeout, check=False)
        assert done.returncode == 0, done.stderr[-1500:]
        return done.stdout

    def reachable() -> bool:
        try:
            return "ready" in run("sh", "echo ready", 40)
        except (AssertionError, subprocess.TimeoutExpired):
            return False

    wait_until(reachable, timeout=180, interval=5, what=f"SSH to rental {rental}")
    yield run


def _get(status: dict[str, Any], path: str, timeout: float = 15) -> dict[str, Any]:
    url = f"http://{status['publicIp']}:{status['healthExternalPort']}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as answer:
        found: dict[str, Any] = json.loads(answer.read())
        return found


def _expected(seed: int, rounds: int) -> list[int]:
    """What the GPU threads have to answer: x = x * A + C applied ``rounds`` times."""
    a, c, total_a, total_c = 1664525, 1013904223, 1, 0
    while rounds:
        if rounds & 1:
            total_a, total_c = total_a * a % 2**32, (total_c * a + c) % 2**32
        a, c = a * a % 2**32, (c * a + c) % 2**32
        rounds >>= 1
    return [((seed + n) * total_a + total_c) % 2**32 for n in range(8)]


def _compute(cluster: Cluster, status: dict[str, Any], name: str) -> None:
    """A long job; the health check has to go on meanwhile."""
    rounds = 1_000_000
    first = _get(status, f"/job?seed=1&rounds={rounds}", 120)
    assert first["results"] == _expected(1, rounds), first
    rounds = min(int(rounds * 25 / max(first["seconds"], 0.01)), 2**32 - 1)
    job = _get(status, f"/job?seed=2&rounds={rounds}", 300)
    assert job["results"] == _expected(2, rounds), job
    now = cluster.status("vastinstances", name)
    assert now["workerHealthy"] is True
    assert now["instanceId"] == status["instanceId"]
    _say(f"{name}: {job['gpu']} computed {rounds} rounds in {job['seconds']}s, still healthy")


def _enroll(cluster: Cluster, flow: dict[str, Any], run: Any, rental: int) -> None:
    ca = (flow["folder"] / "server-ca.crt").read_text()
    script = f"CA_PEM = {ca!r}\n" + (HERE / "rental_agent.py").read_text()
    report = json.loads(run("python3 -", script))
    codes = {k: v for k, v in report.items() if k.endswith("_code")}
    assert codes == {"identity_code": 200, "enroll_code": 200, "reuse_code": 409,
                     "renew_code": 200}, codes
    for pem in (report["certificate"], report["renewed"]):
        names = _names(x509.load_pem_x509_certificate(pem.encode()))
        assert [n.value for n in names] == [report["identity"]]
    assert report["identity"].startswith(f"spiffe://{_domain(cluster)}/worker/{rental}/")
    _say(f"rental {rental}: token traded for a certificate, renewed; reuse refused")


def _connect(cluster: Cluster, flow: dict[str, Any], run: Any, rental: int) -> dict[str, Any]:
    def tunnel(phase: str) -> dict[str, Any]:
        found: dict[str, Any] = wait_until(
            lambda: next((t for t in tunnel_objects(cluster) if t["spec"]["rentalId"] == rental
                          and t.get("status", {}).get("phase") == phase), None),
            timeout=180, what=f"tunnel of rental {rental} is {phase}")
        return found

    token = flow["tunnels"].connector_token(tunnel("Provisioned")["status"]["tunnelId"])
    run("sh", f"curl -fsSL -o /root/cloudflared {CLOUDFLARED} && chmod +x /root/cloudflared\n"
              f"export TUNNEL_TOKEN='{token}'\n"
              "nohup /root/cloudflared tunnel --no-autoupdate run "
              ">/var/log/cloudflared.log 2>&1 </dev/null &\n")
    found = tunnel("Connected")
    time.sleep(15)  # a lookup that comes too early is cached as "no such name"
    host = found["spec"]["route"]["hostname"]
    answer: httpx.Response = wait_until(
        lambda: _public(host), timeout=120, what="an answer through the public name")
    if answer.headers.get("cf-mitigated") == "challenge":
        _say(f"rental {rental}: tunnel connected; the zone challenges this client "
             "(Bot Fight Mode), so no answer of the worker was seen")
    else:
        assert answer.json() == {"release": VERSION}
        _say(f"rental {rental}: the worker answers through the tunnel")
    return found


def _public(host: str) -> httpx.Response | None:
    try:
        answer = httpx.get(f"https://{host}/healthz", timeout=10)
    except httpx.HTTPError:
        return None
    return answer if answer.status_code == 200 or "cf-mitigated" in answer.headers else None


# Alerts


def _alert(alerts: Alerts, name: str, status: str, instance: str, timeout: float = 240) -> None:
    started = time.monotonic()
    wait_until(
        lambda: any(
            (a["labels"]["alertname"], a["status"], a["labels"].get("vastinstance"))
            == (name, status, instance) for a in alerts()),
        timeout=timeout, what=f"{name} {status} for {instance}")
    _say(f"alert {name} {status} for {instance} after {time.monotonic() - started:.0f}s")


def _policy(name: str, event: str) -> dict[str, Any]:
    return {
        "apiVersion": "vast.ai/v1alpha1", "kind": "VastAlert", "metadata": {"name": name},
        "spec": {"instanceRef": {"name": name}, "events": [event],
                 "actions": {"recreate": True}, "pollIntervalSeconds": 10, "cooldownSeconds": 60},
    }


def _wait_healthy(
    cluster: Cluster, real: dict[str, Any], name: str, *old: int,  # noqa: F811
) -> dict[str, Any]:
    def ready() -> dict[str, Any] | None:
        status = _healthy(cluster, real, name)
        done = status and int(status["instanceId"]) not in old
        return status if done and not status.get("rolloverInstanceId") else None

    started = time.monotonic()
    found: dict[str, Any] = wait_until(
        ready, timeout=1800, interval=5, what=f"{name} is healthy on a new rental")
    _say(f"{name}: rental {found['instanceId']} healthy after {time.monotonic() - started:.0f}s")
    return found


def _instance(name: str, template: str, **spec: Any) -> dict[str, Any]:
    found = instance_cr(name, template, f"{name}-offers", healthCheck=HEALTH_CHECK, **spec)
    found["spec"]["templateRef"]["version"] = VERSION
    return found


def _offers(name: str, **spec: Any) -> dict[str, Any]:
    return order_cr(f"{name}-offers", gpu={}, price={"maxPerHour": MAX_PRICE}, verifiedOnly=True,
                    refreshIntervalSeconds=60, maxResults=15, **spec)


def _rentals(real: dict[str, Any]) -> dict[int, dict[str, Any]]:  # noqa: F811
    return {row["id"]: row for row in real["sdk"].show_instances()}


# Scenarios


def _worker_life(cluster: Cluster, real: dict[str, Any], flow: dict[str, Any]) -> None:  # noqa: F811
    cluster.apply(_offers("worker"), _instance("worker", WORKER), _policy("worker", "WorkerUnhealthy"))
    first = _wait_healthy(cluster, real, "worker")
    rental = int(first["instanceId"])
    launch = _rentals(real)[rental]["label"].rsplit("/", 1)[-1]
    _compute(cluster, first, "worker")
    with cluster.port_forward(f"svc/{DEPLOYMENT}", 443, PKI_NS) as base:
        forward = f"{AGENT_PORT}:127.0.0.1:{urlsplit(base).port}"
        with _ssh(real, flow["folder"], rental, forward) as run:
            _enroll(cluster, flow, run, rental)
    with _ssh(real, flow["folder"], rental) as run:
        tunnel = _connect(cluster, flow, run, rental)
        run("sh", "pkill -f gpu_worker.py")
    _say(f"worker: process killed in rental {rental}")

    _alert(flow["alerts"], "VastWorkerUnhealthy", "firing", "worker")
    second = _wait_healthy(cluster, real, "worker", rental)
    _alert(flow["alerts"], "VastWorkerUnhealthy", "resolved", "worker")
    assert cluster.status("vastalerts", "worker")["recreateCount"] == 1
    assert rental not in _rentals(real)
    _compute(cluster, second, "worker")
    old = _record(cluster, launch)
    assert not old or old["spec"]["revokedAt"]
    wait_until(
        lambda: tunnel["status"]["tunnelId"] not in flow["tunnels"].ids(),
        timeout=180, what="the old tunnel is gone")
    zone, host = flow["tunnels"].settings.zone_id, tunnel["spec"]["route"]["hostname"]
    assert flow["tunnels"].api.dns_records(zone, host) == []
    cluster.delete("vastinstances", "worker")
    assert int(second["instanceId"]) not in _rentals(real)


def _spot_life(cluster: Cluster, real: dict[str, Any], flow: dict[str, Any]) -> None:  # noqa: F811
    cluster.apply(_offers("spot", rental={"type": "interruptible"}), _instance("spot", SPOT),
                  _policy("spot", "InstanceStopped"))
    first = _wait_healthy(cluster, real, "spot")
    rental = int(first["instanceId"])
    row = _rentals(real)[rental]
    _say(f"spot: is_bid {row['is_bid']}, min_bid {row['min_bid']}, "
         f"price {row['dph_total']:.4f}, end {first.get('rentalEndTime')}")
    assert row["is_bid"] is True

    left = int(row["end_date"] - time.time())
    cluster.patch_spec("vastinstances", "spot", {"rollover": {"beforeExpirySeconds": left + 60}})
    wait_until(lambda: len(_ours(cluster, "spot")) == 2, timeout=240, what="a replacement")
    assert rental in _rentals(real), "the old rental serves until the new one is healthy"
    cluster.patch_spec("vastinstances", "spot", {"rollover": {"enabled": False}})
    second = _wait_healthy(cluster, real, "spot", rental)
    assert rental not in _rentals(real)
    assert not [a for a in flow["alerts"]() if a["labels"].get("vastinstance") == "spot"]
    _say("spot: replaced before its expiry, without an alert")

    rental = int(second["instanceId"])
    answer = real["sdk"].change_bid(id=rental, price=0.001)
    _say(f"spot: bid of {rental} lowered: {answer}")
    _alert(flow["alerts"], "VastInstanceStopped", "firing", "spot", 600)
    third = _wait_healthy(cluster, real, "spot", rental)
    _alert(flow["alerts"], "VastInstanceStopped", "resolved", "spot")
    assert rental not in _rentals(real)
    cluster.delete("vastinstances", "spot")
    assert int(third["instanceId"]) not in _rentals(real)


def test_whole_flow(cluster: Cluster, real: dict[str, Any], flow: dict[str, Any]) -> None:  # noqa: F811
    with ThreadPoolExecutor(2) as pool:
        lives = [pool.submit(life, cluster, real, flow) for life in (_worker_life, _spot_life)]
        problems = []
        for life in as_completed(lives):
            if problem := life.exception():
                _say(f"FAILED, the other rental goes on: {problem!r}")
                problems.append(problem)
    if problems:
        raise problems[0]
    logs = cluster.operator_logs(5000)
    assert "Traceback" not in logs, logs[-4000:]
    assert "inconsistencies" not in logs, "the API server stored another status than it was sent"

"""Real Vast.ai e2e on a plain ubuntu:22.04 worker. COSTS MONEY.

    VASTOP_E2E_KIND=kind-vastop-test VASTOP_REAL_VAST=1 \\
        uv run pytest tests/e2e_kind/test_real_vast_ubuntu.py -v -s

The worker is what production runs: ``runtype: ssh`` with an ``onstart``
script. The script installs python3 and starts a custom health server on
port 8080: ``/healthz`` answers 503 while the worker "warms up" (WARMUP_S
seconds) and 200 afterwards, with the RELEASE env var in the body so a
blue-green switch is visible from outside.

Scenarios (sequential, at most three rentals at once):

1. VastTemplate + VastInstance (BlueGreen): Running, healthy, template
   change -> green health-gated and promoted, blue destroyed, the retained
   previous template deleted once unused.
2. VastInstanceGroup (2 replicas, spreadBy hostId, maxSurge 1): two healthy
   replicas on distinct hosts, template change -> rolled one at a time,
   scale to 1 -> the extra rental destroyed, delete -> every rental gone.

Teardown (shared with test_real_vast.py) destroys only rentals this module
created and asserts that pre-existing rentals are untouched.
"""

from __future__ import annotations

import base64
import time
from typing import Any

from .harness import Cluster, instance_cr, order_cr, template_cr, wait_until
from .test_real_vast import MAX_PRICE, _ours, real  # noqa: F401  (fixture)

GROUP_KIND = {"apiVersion": "vast.ai/v1alpha1", "kind": "VastInstanceGroup"}
WARMUP_S = 45

HEALTH_SERVER = f"""
import http.server, os, socket, time
START = time.time()
RELEASE = os.environ.get("RELEASE", "v1")

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/healthz":
            self.send_response(404); self.end_headers(); return
        warm = time.time() - START >= {WARMUP_S}
        body = f"{{'ok' if warm else 'warming'}} {{RELEASE}} {{socket.gethostname()}}".encode()
        self.send_response(200 if warm else 503)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass

http.server.ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
"""

ONSTART = (
    "export DEBIAN_FRONTEND=noninteractive; "
    "(command -v python3 || (apt-get update -qq && apt-get install -y -qq python3)) "
    ">/var/log/hc-install.log 2>&1; "
    f"echo {base64.b64encode(HEALTH_SERVER.encode()).decode()} | base64 -d > /root/hc.py; "
    "nohup python3 /root/hc.py >/var/log/hc.log 2>&1 &"
)

HEALTH_CHECK = {
    "port": 8080,
    "path": "/healthz",
    "initialDelaySeconds": 60,
    "intervalSeconds": 10,
    "failureThreshold": 12,
    "timeoutSeconds": 5,
}
# Vast.ai sometimes stops a rental while it loads; the operator then takes
# another host, as it would in production.
SELF_HEALING = {
    "restartPolicy": "Always", "restartGraceSeconds": 60, "minRestartIntervalSeconds": 60,
}
BLUE_GREEN = {"type": "BlueGreen", "timeoutSeconds": 1500}


def _template(name: str, release: str) -> dict[str, Any]:
    return template_cr(
        name,
        image="ubuntu:22.04",
        runtype="ssh",
        diskGB=16,
        ports=[8080],
        env={"RELEASE": release},
        onstart=ONSTART,
        # Keep no old version: the test checks the old one is deleted once
        # nothing runs from it.
        retainPrevious=0,
    )


def _order(name: str, **placement: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "gpu": {},
        "price": {"maxPerHour": MAX_PRICE},
        "verifiedOnly": True,
        "refreshIntervalSeconds": 600,
        "maxResults": 15,
    }
    if placement:
        spec["placement"] = placement
    return order_cr(name, **spec)


def _ready(cluster: Cluster, template: str, order: str) -> None:
    wait_until(
        lambda: cluster.status("vasttemplates", template).get("phase") == "Ready",
        timeout=120,
        what=f"{template} Ready",
    )
    wait_until(
        lambda: cluster.status("vastorders", order).get("matchCount"),
        timeout=180,
        what=f"{order} matches",
    )


def _healthy(cluster: Cluster, real: dict[str, Any], name: str) -> dict[str, Any] | None:  # noqa: F811
    real["created"] |= _ours(cluster, name)
    st = cluster.status("vastinstances", name)
    return st if st.get("phase") == "Running" and st.get("workerHealthy") is True else None


def _vast_template_hashes(sdk: Any, prefix: str) -> set[str]:
    rows = sdk.search_templates(query={"name": {"eq": prefix}})
    rows = rows if isinstance(rows, list) else (rows or {}).get("templates", [])
    return {r["hash_id"] for r in rows}


def test_real_ubuntu_instance_blue_green(cluster: Cluster, real: dict[str, Any]) -> None:  # noqa: F811
    sdk = real["sdk"]
    cluster.apply(_template("ub-t", "v1"), _order("ub-o"))
    _ready(cluster, "ub-t", "ub-o")
    v1_hash = cluster.status("vasttemplates", "ub-t")["vastTemplateHash"]

    cluster.apply(
        instance_cr("ub-i", "ub-t", "ub-o", healthCheck=HEALTH_CHECK, updateStrategy=BLUE_GREEN)
    )
    t0 = time.monotonic()
    blue = wait_until(
        lambda: _healthy(cluster, real, "ub-i"), timeout=1500, interval=10, what="blue healthy"
    )
    blue_id = int(blue["instanceId"])
    print(
        f"\nblue {blue_id} healthy after {time.monotonic() - t0:.0f}s at "
        f"{blue['publicIp']}:{blue['healthExternalPort']} host={blue.get('hostId')}"
    )
    assert blue["resolvedTemplate"] == "ub-t@1"

    cluster.patch_spec("vasttemplates", "ub-t", {"env": {"RELEASE": "v2"}})

    def promoted() -> dict[str, Any] | None:
        real["created"] |= _ours(cluster, "ub-i")
        st = cluster.status("vastinstances", "ub-i")
        moved = st.get("instanceId") and int(st["instanceId"]) != blue_id
        return st if moved and not st.get("rolloverInstanceId") else None

    t0 = time.monotonic()
    green = wait_until(promoted, timeout=1800, interval=10, what="green promoted")
    print(f"green {green['instanceId']} promoted after {time.monotonic() - t0:.0f}s")
    assert "Blue-green update complete" in green["message"]
    assert green["resolvedTemplate"] == "ub-t@2"
    live = {i["id"] for i in sdk.show_instances()}
    assert blue_id not in live and int(green["instanceId"]) in live

    # The retained v1 template is deleted once no rental and no marker uses it.
    wait_until(
        lambda: v1_hash not in _vast_template_hashes(sdk, "ub-t"),
        timeout=300,
        interval=15,
        what="v1 template pruned",
    )
    tmpl = cluster.status("vasttemplates", "ub-t")
    assert tmpl["phase"] == "Ready" and not tmpl.get("drift")

    cluster.delete("vastinstances", "ub-i")
    assert int(green["instanceId"]) not in {i["id"] for i in sdk.show_instances()}
    cluster.delete("vasttemplates", "ub-t")
    assert not _vast_template_hashes(sdk, "ub-t"), "template left on the account"


def test_real_ubuntu_group(cluster: Cluster, real: dict[str, Any]) -> None:  # noqa: F811
    sdk = real["sdk"]
    cluster.apply(_template("ubg-t", "v1"), _order("ubg-o", spreadBy=["hostId", "machineId"]))
    _ready(cluster, "ubg-t", "ubg-o")
    cluster.apply(
        {
            **GROUP_KIND,
            "metadata": {"name": "ubg"},
            "spec": {
                "replicas": 2,
                "maxSurge": 1,
                "templateRef": {"name": "ubg-t"},
                "orderRef": {"name": "ubg-o"},
                "instanceTemplate": {"healthCheck": HEALTH_CHECK, "updateStrategy": BLUE_GREEN},
            },
        }
    )
    children = ("ubg-0", "ubg-1")

    def all_healthy() -> list[dict[str, Any]] | None:
        states = [_healthy(cluster, real, c) for c in children]
        return states if all(states) else None

    t0 = time.monotonic()
    blues = wait_until(all_healthy, timeout=1800, interval=10, what="2 replicas healthy")
    print(f"\nreplicas healthy after {time.monotonic() - t0:.0f}s")
    hosts = [b.get("hostId") for b in blues]
    assert None not in hosts and len(set(hosts)) == 2, f"replicas share a host: {hosts}"
    blue_ids = {int(b["instanceId"]) for b in blues}
    group = cluster.status("vastinstancegroups", "ubg")
    assert group["phase"] == "Ready" and group["readyReplicas"] == 2

    cluster.patch_spec("vasttemplates", "ubg-t", {"env": {"RELEASE": "v2"}})
    peak, t0 = 0, time.monotonic()
    deadline = t0 + 3000
    while time.monotonic() < deadline:
        states = []
        for c in children:
            real["created"] |= _ours(cluster, c)
            states.append(cluster.status("vastinstances", c))
        peak = max(peak, sum(1 for s in states if s.get("rolloverInstanceId")))
        done = all(
            s.get("resolvedTemplate") == "ubg-t@2" and not s.get("rolloverInstanceId")
            for s in states
        )
        if done:
            break
        time.sleep(10)
    else:
        raise AssertionError("group did not finish the blue-green update")
    print(f"group rolled to v2 in {time.monotonic() - t0:.0f}s, peak surge {peak}")
    assert peak == 1, f"maxSurge=1 but {peak} replacements ran at once"
    greens = {int(s["instanceId"]) for s in states}
    live = {i["id"] for i in sdk.show_instances()}
    assert not blue_ids & live, "a blue rental survived the update"
    assert greens <= live
    hosts = [s.get("hostId") for s in states]
    assert len(set(hosts)) == 2, f"greens share a host: {hosts}"

    cluster.kubectl(
        "patch",
        "vastinstancegroups.vast.ai",
        "ubg",
        "-n",
        "vastop-e2e",
        "--type=merge",
        "-p",
        '{"spec":{"replicas":1}}',
    )
    gone = int(cluster.status("vastinstances", "ubg-1")["instanceId"])
    wait_until(
        lambda: (
            cluster.get("vastinstances", "ubg-1") is None
            and gone not in {i["id"] for i in sdk.show_instances()}
        ),
        timeout=180,
        what="scale-down destroyed ubg-1",
    )
    kept = int(cluster.status("vastinstances", "ubg-0")["instanceId"])
    assert kept in {i["id"] for i in sdk.show_instances()}

    cluster.delete("vastinstancegroups", "ubg")
    wait_until(
        lambda: (
            cluster.get("vastinstances", "ubg-0") is None
            and kept not in {i["id"] for i in sdk.show_instances()}
        ),
        timeout=240,
        what="group delete destroyed every rental",
    )

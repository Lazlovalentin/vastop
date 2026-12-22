"""O04: two operator processes, one kind API server, a fake Vast.ai API.

The operators run as local processes so a test can kill (-9), stop (SIGSTOP)
and resume them at an exact moment; Kubernetes, the Lease and the CRDs are
real. Each process has its own dummy API key, so the fake knows who called.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fakevast.server import FakeVast, serve

from .conftest import _clean_crs
from .harness import (
    CHART,
    RELEASE,
    SYSTEM_NS,
    Cluster,
    FakeAdmin,
    instance_cr,
    order_cr,
    template_cr,
    wait_until,
)

LEASE = "vastop-ha-e2e"
DEPLOYMENT = f"deploy/{RELEASE}-vastai-operator"
BLUE_GREEN = {"updateStrategy": {"type": "BlueGreen", "requireHealthy": False}}


class Operators:
    """Starts operator processes and knows which one leads."""

    def __init__(self, cluster: Cluster, fake: FakeVast, url: str, tmp: Path) -> None:
        self.cluster, self.fake, self.tmp = cluster, fake, tmp
        kubeconfig = tmp / "kubeconfig"
        kubeconfig.write_text(cluster.kubectl("config", "view", "--minify", "--flatten", "--raw"))
        kubeconfig.chmod(0o600)
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("VAST")},
            "KUBECONFIG": str(kubeconfig),
            "VAST_URL": url,
            "VAST_LEASE_NAMESPACE": SYSTEM_NS,
            "VAST_LEASE_NAME": LEASE,
            "VAST_LEASE_DURATION": "6",
            "VAST_LEASE_RENEW_DEADLINE": "4",
            "VAST_LEASE_RETRY": "1",
            "VAST_SYNC_INTERVAL": "3",
            "VAST_ORDER_REFRESH": "5",
            "VAST_CREATE_SETTLE_SECONDS": "15",
            "VAST_TEMPLATE_MODE": "manage",
        }
        self.procs: dict[str, subprocess.Popen[bytes]] = {}

    def start(self, key: str) -> None:
        log = (self.tmp / f"{key}.log").open("ab")
        self.procs[key] = subprocess.Popen(
            [sys.executable, "-m", "vastai_operator"],
            env={**self.env, "VAST_API_KEY": key}, stdout=log, stderr=log,
        )

    def log(self, key: str) -> str:
        return (self.tmp / f"{key}.log").read_text()

    def leads(self, key: str) -> bool:
        return "Active operator:" in self.log(key)

    def start_pair(self) -> None:
        self.start("key-a")
        wait_until(lambda: self.leads("key-a"), timeout=30, what="first leader")
        self.start("key-b")
        wait_until(lambda: "Waiting for lease" in self.log("key-b"), timeout=30, what="standby")

    def stop_all(self) -> None:
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.send_signal(signal.SIGCONT)
                proc.kill()
                proc.wait(10)

    # ---- what happened on Vast.ai

    def calls(self, method: str, prefix: str, caller: str | None = None) -> list[dict[str, Any]]:
        with self.fake.lock:
            return [
                c for c in self.fake.calls
                if c["method"] == method and c["path"].startswith(prefix)
                and caller in (None, c["caller"])
            ]

    def creates(self, caller: str | None = None) -> int:
        return len(self.calls("PUT", "/api/v0/asks/", caller))

    def rentals(self) -> set[int]:
        with self.fake.lock:
            return set(self.fake.instances)

    def status(self) -> dict[str, Any]:
        return self.cluster.status("vastinstances", "inst")

    def running(self, timeout: float = 60) -> int:
        st = wait_until(
            lambda: (s := self.status()).get("phase") == "Running" and s.get("instanceId") and s,
            timeout=timeout, what="instance Running",
        )
        return int(st["instanceId"])


@pytest.fixture(scope="module")
def quiet_cluster(cluster: Cluster) -> Iterator[Cluster]:
    """CRDs of this checkout, and no in-cluster operator reacting to our CRs."""
    cluster.apply_files(*sorted((CHART / "crds").glob("*.yaml")), server_side=True)
    cluster.kubectl("create", "namespace", SYSTEM_NS, check=False)
    cluster.kubectl("scale", "-n", SYSTEM_NS, DEPLOYMENT, "--replicas=0", check=False)
    cluster.kubectl(
        "wait", "-n", SYSTEM_NS, "--for=delete", "pod",
        "-l", f"app.kubernetes.io/instance={RELEASE}", "--timeout=60s", check=False,
    )
    yield cluster
    cluster.kubectl("scale", "-n", SYSTEM_NS, DEPLOYMENT, "--replicas=1", check=False)


@pytest.fixture
def ops(quiet_cluster: Cluster, tmp_path: Path) -> Iterator[Operators]:
    c = quiet_cluster
    fake = FakeVast()
    fake.faults.boot_seconds = 0.5
    server = serve(fake, "127.0.0.1", 0)
    for i in (1, 2, 3, 4):
        fake.add_offer({"id": i, "dph_total": 0.1 * i})
    c.kubectl("delete", "lease", LEASE, "-n", SYSTEM_NS, "--ignore-not-found")
    operators = Operators(c, fake, f"http://127.0.0.1:{server.server_address[1]}", tmp_path)
    operators.start_pair()
    try:
        yield operators
    except BaseException:
        raise
    finally:
        if not any(p.poll() is None for p in operators.procs.values()):
            operators.start("key-z")  # finalizers need a live operator
        fake.faults.__init__()  # type: ignore[misc]
        _clean_crs(c)
        operators.stop_all()
        server.shutdown()
        fake.reset()


def _apply(ops: Operators, **spec: Any) -> None:
    ops.cluster.apply(template_cr("tmpl"), order_cr("ord"))
    wait_until(
        lambda: ops.cluster.status("vasttemplates", "tmpl").get("phase") == "Ready"
        and ops.cluster.status("vastorders", "ord").get("cheapestOfferId"),
        timeout=40, what="template and order",
    )
    ops.cluster.apply(instance_cr("inst", "tmpl", "ord", **spec))


def _hold_next_create(ops: Operators, seconds: float) -> None:
    """The machine is rented at once; the answer arrives ``seconds`` later."""
    ops.fake.faults.create_delay_seconds = seconds
    ops.fake.faults.create_delay_count = 1


def _new_rental(ops: Operators, before: set[int]) -> int:
    return int(wait_until(lambda: ops.rentals() - before, timeout=60, what="a rental").pop())


def test_standby_does_nothing_and_clean_stop_hands_over(ops: Operators) -> None:
    _apply(ops)
    ops.running()
    assert ops.calls("GET", "/", "key-b") == []
    assert ops.calls("POST", "/", "key-b") == []
    assert ops.creates("key-b") == 0

    ops.procs["key-a"].terminate()
    wait_until(lambda: ops.leads("key-b"), timeout=30, what="handover")
    assert ops.procs["key-a"].wait(30) == 0
    wait_until(lambda: ops.calls("GET", "/", "key-b"), timeout=40, what="new leader works")
    assert ops.creates() == 1


def test_leader_killed_between_create_and_status(ops: Operators) -> None:
    """T01: the new leader finds the rental by its label instead of renting again."""
    _hold_next_create(ops, 20)
    _apply(ops)
    rental = _new_rental(ops, set())
    assert ops.status().get("operation"), "intent is stored before the create"
    ops.procs["key-a"].kill()
    assert ops.running(timeout=90) == rental
    assert ops.rentals() == {rental}
    assert ops.creates() == 1
    assert not ops.status().get("operation")


def test_paused_leader_wakes_up_to_a_new_one(ops: Operators) -> None:
    """T13: SIGSTOP with a create on the wire, then SIGCONT after the takeover."""
    _hold_next_create(ops, 3)
    _apply(ops)
    rental = _new_rental(ops, set())
    ops.procs["key-a"].send_signal(signal.SIGSTOP)
    assert ops.running(timeout=90) == rental
    ops.procs["key-a"].send_signal(signal.SIGCONT)
    assert ops.procs["key-a"].wait(30) == 1, "the old leader exits, it does not carry on"
    before = ops.status()["instanceId"]
    ops.start("key-a2")  # what the kubelet does: a fresh standby
    wait_until(lambda: "Waiting for lease" in ops.log("key-a2"), timeout=30, what="new standby")
    assert ops.status()["instanceId"] == before == rental
    assert ops.creates() == 1
    assert ops.calls("DELETE", "/") == []


def test_lease_taken_by_someone_else_stops_the_leader(ops: Operators) -> None:
    _apply(ops)
    rental = ops.running()
    ops.cluster.kubectl(
        "patch", "lease", LEASE, "-n", SYSTEM_NS, "--type=merge",
        "-p", json.dumps({"spec": {"holderIdentity": "intruder", "leaseTransitions": 99}}),
    )
    assert ops.procs["key-a"].wait(20) == 1
    wait_until(lambda: ops.leads("key-b"), timeout=30, what="takeover after expiry")
    assert ops.running() == rental
    assert ops.creates() == 1


def test_leader_killed_after_green_launch(ops: Operators) -> None:
    """T14: blue keeps running, the existing green is adopted, never a third rental."""
    _apply(ops, **BLUE_GREEN)
    blue = ops.running()
    _hold_next_create(ops, 20)
    ops.cluster.patch_spec("vasttemplates", "tmpl", {"env": {"V": "2"}})
    green = _new_rental(ops, {blue})
    ops.procs["key-a"].kill()
    wait_until(
        lambda: ops.status().get("instanceId") == green, timeout=90, what="green promoted"
    )
    wait_until(lambda: ops.rentals() == {green}, timeout=30, what="blue destroyed")
    assert ops.creates() == 2
    (destroy,) = ops.calls("DELETE", "/api/v0/instances/")
    assert destroy["path"] == f"/api/v0/instances/{blue}/"


def test_delete_survives_failures_and_a_crash_and_spares_others(ops: Operators) -> None:
    """T20 plus repeated destroy: only the managed rental goes."""
    _apply(ops)
    own = ops.running()
    ops.fake.add_offer({"id": 90})
    ops.fake.add_offer({"id": 91})
    foreign = {
        ops.fake.create_instance(90, {"label": "inst"})[1]["new_contract"],
        ops.fake.create_instance(91, {"label": "vastop/inst/another-uid/op"})[1]["new_contract"],
    }
    ops.fake.faults.destroy_status = [500] * 50
    ops.cluster.delete("vastinstances", "inst", wait=False)
    wait_until(lambda: ops.calls("DELETE", "/api/v0/instances/"), timeout=30, what="destroy try")
    ops.procs["key-a"].kill()
    assert ops.cluster.get("vastinstances", "inst"), "finalizer holds until the rental is gone"
    ops.fake.faults.destroy_status = []
    wait_until(
        lambda: ops.cluster.get("vastinstances", "inst") is None, timeout=90, what="CR deleted"
    )
    assert ops.rentals() == foreign
    assert {c["path"] for c in ops.calls("DELETE", "/api/v0/instances/")} == {
        f"/api/v0/instances/{own}/"
    }


def test_two_candidates_block_until_a_person_decides(ops: Operators) -> None:
    _hold_next_create(ops, 20)
    _apply(ops)
    rental = _new_rental(ops, set())
    ops.procs["key-a"].kill()
    label = ops.status()["operation"]["label"]
    ops.fake.add_offer({"id": 90})
    twin = ops.fake.create_instance(90, {"label": label})[1]["new_contract"]
    wait_until(lambda: ops.leads("key-b"), timeout=30, what="takeover")
    wait_until(
        lambda: str(twin) in (ops.status().get("operationBlocked") or ""),
        timeout=60, what="blocked status",
    )
    assert ops.rentals() == {rental, twin}, "nothing is rented or destroyed meanwhile"
    ops.fake.destroy(twin)
    assert ops.running(timeout=90) == rental
    assert ops.creates() == 1


def test_observe_only_on_the_real_api_server(ops: Operators) -> None:
    ops.fake.add_offer({"id": 90})
    manual = ops.fake.create_instance(90, {"label": "by hand"})[1]["new_contract"]
    cr = instance_cr("inst", "tmpl", "ord")
    cr["spec"] = {"externalInstanceId": manual}
    ok, message = ops.cluster.dry_run(cr)
    assert not ok
    assert "ObserveOnly" in message
    cr["spec"] = {}
    assert not ops.cluster.dry_run(cr)[0], "refs stay required for managed instances"

    cr["spec"] = {"managementPolicy": "ObserveOnly", "externalInstanceId": manual}
    ops.cluster.apply(cr)
    st = wait_until(
        lambda: (s := ops.status()).get("phase") == "Running" and s, timeout=60, what="observed"
    )
    assert st["observedInstanceId"] == manual
    ops.cluster.delete("vastinstances", "inst")
    assert ops.rentals() == {manual}
    assert ops.creates() == 0


def test_two_pods_from_the_chart(cluster: Cluster, fake: FakeAdmin) -> None:
    """The chart's RBAC and env: two pods, one leader, killed during a create."""
    cluster.install_operator(
        CHART, "vastop", "e2e", replicas=2,
        extra_env={
            "VAST_LEASE_DURATION": "10", "VAST_LEASE_RENEW_DEADLINE": "7", "VAST_LEASE_RETRY": "2",
            "VAST_CREATE_SETTLE_SECONDS": "30",
        },
    )
    lease = f"{RELEASE}-vastai-operator"

    def _holder() -> str:
        return cluster.kubectl(
            "get", "lease", lease, "-n", SYSTEM_NS, "-o", "jsonpath={.spec.holderIdentity}",
            check=False,
        ).split("_")[0]

    def _pods() -> set[str]:
        out = cluster.kubectl(
            "get", "pods", "-n", SYSTEM_NS, "-l", f"app.kubernetes.io/instance={RELEASE}",
            "--field-selector=status.phase=Running",
            "-o", "jsonpath={.items[*].metadata.name}",
        )
        return set(out.split())

    leader = wait_until(lambda: _holder() in _pods() and _holder(), timeout=60, what="leader pod")
    assert len(_pods()) == 2
    fake.faults(create_delay_seconds=30, create_delay_count=1)
    cluster.apply(template_cr("tmpl"), order_cr("ord"), instance_cr("inst", "tmpl", "ord"))
    rental = wait_until(fake.instances, timeout=120, what="a rental")[0]["id"]
    cluster.kubectl("delete", "pod", leader, "-n", SYSTEM_NS, "--grace-period=0", "--force")
    st = wait_until(
        lambda: (s := cluster.status("vastinstances", "inst")).get("phase") == "Running" and s,
        timeout=150, what="Running after failover",
    )
    assert st["instanceId"] == rental
    assert _holder() != leader
    assert len(fake.creates()) == 1
    assert [i["id"] for i in fake.instances()] == [rental]

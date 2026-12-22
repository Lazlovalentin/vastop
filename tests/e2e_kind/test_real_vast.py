"""Real Vast.ai e2e: the operator in kind rents real machines. COSTS MONEY.

Opt-in only:

    VASTOP_E2E_KIND=kind-vastop-test VASTOP_REAL_VAST=1 \\
    VASTOP_REAL_KEY_FILE=~/.config/vastai/vast_api_key \\
        uv run pytest tests/e2e_kind/test_real_vast.py -v -s

Guards: offers are capped at MAX_PRICE per hour; every rental the test
creates is destroyed in teardown even when an assertion fails; rentals that
existed before the test are recorded and must be untouched afterwards. The
key is loaded into a kind Secret from the file and never printed.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from .harness import (
    CHART,
    NAMESPACE,
    SYSTEM_NS,
    Cluster,
    instance_cr,
    order_cr,
    template_cr,
    wait_until,
)

KEY_FILE = Path(
    os.path.expanduser(os.environ.get("VASTOP_REAL_KEY_FILE", "~/.config/vastai/vast_api_key"))
)
MAX_PRICE = float(os.environ.get("VASTOP_REAL_MAX_PRICE", "0.08"))
SECRET = "vast-real-key"
IMAGE = "valentynandreishyn/vast-healthcheck-test:latest"

pytestmark = pytest.mark.skipif(
    os.environ.get("VASTOP_REAL_VAST") != "1" or not KEY_FILE.exists(),
    reason="real Vast.ai e2e is opt-in (VASTOP_REAL_VAST=1)",
)


def _real_sdk() -> Any:
    """The genuine SDK; tests/conftest.py replaced ``vastai`` with a stub."""
    import importlib
    import sys

    stub = sys.modules.pop("vastai")
    try:
        module = importlib.import_module("vastai")
    finally:
        real = sys.modules["vastai"]
        sys.modules["vastai"] = stub
    del module
    return real.VastAI(api_key=KEY_FILE.read_text().strip())


@pytest.fixture(scope="module")
def real(cluster: Cluster) -> Iterator[dict[str, Any]]:
    sdk = _real_sdk()
    before = {i["id"]: i["actual_status"] for i in sdk.show_instances()}
    cluster.kubectl("create", "namespace", SYSTEM_NS, check=False)
    manifest = subprocess.run(
        [
            "kubectl",
            "--context",
            cluster.context,
            "-n",
            SYSTEM_NS,
            "create",
            "secret",
            "generic",
            SECRET,
            f"--from-file=VAST_API_KEY={KEY_FILE}",
            "--dry-run=client",
            "-o",
            "yaml",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    cluster.kubectl("apply", "-f", "-", stdin=manifest)
    cluster.install_operator(
        CHART,
        "vastop",
        "e2e",
        api_key_secret=SECRET,
        config={
            "syncIntervalSeconds": 15,
            "healthProbeIntervalSeconds": 10,
            "orderRefreshSeconds": 120,
        },
    )
    ctx = {"sdk": sdk, "before": before, "created": set()}
    try:
        yield ctx
    finally:
        _teardown(cluster, ctx)


def account_env(sdk: Any) -> list[str]:
    """Names (never values) of the account-level env vars the test may accept.

    Vast.ai injects them into every rental, so the hosts of the test rentals get
    them too. The operator refuses that unless VASTOP_REAL_ACCOUNT_ENV=1 says
    that it is wanted for this account.
    """
    names = sorted(sdk.client.get("/secrets/").json()["secrets"])
    if names and os.environ.get("VASTOP_REAL_ACCOUNT_ENV") != "1":
        pytest.skip("the account has env vars that every rental would get")
    return names


def _ours(cluster: Cluster, name: str) -> set[int]:
    st = cluster.status("vastinstances", name)
    return {int(st[k]) for k in ("instanceId", "rolloverInstanceId") if st.get(k)}


def _teardown(cluster: Cluster, ctx: dict[str, Any]) -> None:
    sdk = ctx["sdk"]
    for plural in ("vastinstancegroups", "vastinstances", "vastorders", "vasttemplates"):
        cluster.kubectl(
            "delete",
            f"{plural}.vast.ai",
            "--all",
            "-n",
            NAMESPACE,
            "--wait=true",
            "--timeout=180s",
            check=False,
        )
    # Belt and braces: anything the test saw itself create must be gone.
    for iid in ctx["created"]:
        try:
            row = sdk.show_instance(id=iid)
        except Exception:
            row = None
        if row:
            sdk.destroy_instance(id=iid)
    after = {i["id"]: i["actual_status"] for i in sdk.show_instances()}
    leaked = set(after) - set(ctx["before"])
    for iid in leaked & ctx["created"]:
        sdk.destroy_instance(id=iid)
    untouched = {k: v for k, v in after.items() if k in ctx["before"]}
    assert set(untouched) == set(ctx["before"]), "a pre-existing rental disappeared"
    assert not (leaked - ctx["created"]), f"unknown new rentals: {leaked}"


def test_real_blue_green_template_change(cluster: Cluster, real: dict[str, Any]) -> None:
    sdk = real["sdk"]
    cluster.apply(
        template_cr(
            "real-t",
            image=IMAGE,
            diskGB=16,
            ports=[8080],
            env={"HEALTH_PORT": "8080"},
            onstart="python3 /healthserver.py",
        ),
        order_cr(
            "real-o",
            gpu={},
            price={"maxPerHour": MAX_PRICE},
            verifiedOnly=True,
            refreshIntervalSeconds=600,
            maxResults=10,
        ),
    )
    wait_until(
        lambda: cluster.status("vasttemplates", "real-t").get("phase") == "Ready",
        timeout=120,
        what="template Ready",
    )
    wait_until(
        lambda: cluster.status("vastorders", "real-o").get("matchCount"),
        timeout=180,
        what="order matches",
    )
    cheapest = cluster.status("vastorders", "real-o")["cheapestPricePerHour"]
    assert cheapest <= MAX_PRICE

    cluster.apply(
        instance_cr(
            "real-i",
            "real-t",
            "real-o",
            healthCheck={
                "port": 8080,
                "path": "/healthz",
                "initialDelaySeconds": 60,
                "intervalSeconds": 10,
                "failureThreshold": 6,
                "timeoutSeconds": 5,
            },
            updateStrategy={"type": "BlueGreen", "timeoutSeconds": 1200},
        )
    )

    def blue_healthy() -> dict[str, Any] | None:
        real["created"] |= _ours(cluster, "real-i")
        st = cluster.status("vastinstances", "real-i")
        return st if st.get("workerHealthy") is True else None

    blue = wait_until(blue_healthy, timeout=1200, interval=10, what="blue healthy")
    blue_id = int(blue["instanceId"])
    print(f"blue {blue_id} healthy at {blue.get('publicIp')}")

    cluster.patch_spec("vasttemplates", "real-t", {"env": {"HEALTH_PORT": "8080", "RELEASE": "v2"}})

    def promoted() -> dict[str, Any] | None:
        real["created"] |= _ours(cluster, "real-i")
        st = cluster.status("vastinstances", "real-i")
        done = st.get("instanceId") and int(st["instanceId"]) != blue_id
        return st if done and not st.get("rolloverInstanceId") else None

    t0 = time.monotonic()
    st = wait_until(promoted, timeout=1500, interval=10, what="green promoted")
    print(f"green {st['instanceId']} promoted after {time.monotonic() - t0:.0f}s: {st['message']}")
    assert "Blue-green update complete" in st["message"]
    assert st["resolvedTemplate"] == "real-t@2"

    live = {i["id"] for i in sdk.show_instances()}
    assert blue_id not in live
    assert int(st["instanceId"]) in live

    cluster.delete("vastinstances", "real-i")
    live = {i["id"] for i in sdk.show_instances()}
    assert int(st["instanceId"]) not in live

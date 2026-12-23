"""Spend limits and cost metrics on real Vast.ai. COSTS MONEY (a few cents).

    VASTOP_E2E_KIND=kind-vastop-test VASTOP_REAL_VAST=1 \\
        uv run pytest tests/e2e_kind/test_real_vast_safety.py -v -s

A limit just above what the account costs now refuses the launch. With room for
one cheap machine the same VastInstance starts, and Vast.ai bills what the limit
was checked with, although most of the storage price is not in the search price.
"""

from __future__ import annotations

from typing import Any

import httpx

from .harness import CHART, SYSTEM_NS, Cluster, instance_cr, template_cr, wait_until
from .test_real_vast import MAX_PRICE, SECRET, _ours, pytestmark, real  # noqa: F401
from .test_real_vast_ubuntu import _order, _ready

DISK_GB = 100


def _account_cost(sdk: Any) -> float:
    return sum(row["dph_total"] or 0.0 for row in sdk.show_instances())


def _install(cluster: Cluster, limit: float) -> None:
    cluster.install_operator(
        CHART, "vastop", "e2e", api_key_secret=SECRET,
        config={"syncIntervalSeconds": 15, "orderRefreshSeconds": 120,
                "maxHourlyCostUSD": round(limit, 4)},
    )


def _metric(text: str, name: str) -> float | None:
    lines = [line for line in text.splitlines() if line.startswith(name)]
    return float(lines[0].rsplit(" ", 1)[1]) if lines else None


def test_real_spend_limit(cluster: Cluster, real: dict[str, Any]) -> None:  # noqa: F811
    sdk = real["sdk"]
    base = _account_cost(sdk)
    # A limit gives way by 2 %: even with that no machine fits.
    _install(cluster, max(base / 1.02, 0.001))
    order = _order("safe-o")
    # Without it Vast.ai rents a machine with less disk and gives what there is.
    order["spec"]["diskGB"] = DISK_GB
    cluster.apply(
        template_cr("safe-t", image="ubuntu:22.04", runtype="ssh", diskGB=DISK_GB), order
    )
    _ready(cluster, "safe-t", "safe-o")
    cluster.apply(instance_cr("safe-i", "safe-t", "safe-o"))
    refusal = wait_until(
        lambda: cluster.status("vastinstances", "safe-i").get("spendLimit"),
        timeout=240, what="the launch is refused",
    )
    print(f"\nrefused: {refusal}")
    assert not _ours(cluster, "safe-i")
    assert set(real["before"]) == {row["id"] for row in sdk.show_instances()}

    _install(cluster, base + 3 * MAX_PRICE)

    def running() -> dict[str, Any] | None:
        real["created"] |= _ours(cluster, "safe-i")
        status = cluster.status("vastinstances", "safe-i")
        return status if status.get("instanceId") else None

    status = wait_until(running, timeout=600, interval=5, what="the launch goes through")
    row = next(r for r in sdk.show_instances() if r["id"] == int(status["instanceId"]))
    offer = next(
        o for o in cluster.status("vastorders", "safe-o")["matchingOffers"]
        if o["id"] == status["offerId"]
    )
    checked = offer["pricePerHour"] + offer["storageCostPerGBMonth"] * (DISK_GB - 5) / 720
    print(f"search {offer['pricePerHour']:.4f}, checked {checked:.4f}, billed {row['dph_total']:.4f}")
    assert row["disk_space"] == DISK_GB
    assert abs(checked - row["dph_total"]) <= 0.02 * row["dph_total"]
    wait_until(
        lambda: "spendLimit" not in cluster.status("vastinstances", "safe-i"),
        timeout=60, what="the refusal is gone",
    )

    with cluster.port_forward("deploy/vastop-vastai-operator", 8080, SYSTEM_NS) as url:

        def scrape() -> str | None:
            try:
                text = httpx.get(f"{url}/metrics", timeout=10).text
            except httpx.HTTPError:  # the port-forward is not up yet
                return None
            cost = _metric(text, "vastop_instance_cost_dollars_per_hour")
            return text if cost and _metric(text, "vastop_account_credit_dollars") else None

        text = wait_until(scrape, timeout=180, interval=3, what="cost and credit metrics")
    cost = _metric(text, "vastop_instance_cost_dollars_per_hour")
    assert cost is not None and abs(cost - row["dph_total"]) <= 0.02 * row["dph_total"]

    cluster.delete("vastinstances", "safe-i")
    assert int(status["instanceId"]) not in {r["id"] for r in sdk.show_instances()}

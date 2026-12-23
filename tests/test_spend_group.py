"""spec.maxHourlyCostUSD of a VastInstanceGroup, with the harness of the rollout tests."""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import pytest

from tests.test_direct_lookup import _no_template_writes  # noqa: F401 -- fixture
from tests.test_group_rollout import Cluster, cluster  # noqa: F401 -- fixture
from tests.test_operations import NS, world  # noqa: F401 -- fixture
from vastai_operator import labels, spend, surge


@pytest.fixture(autouse=True)
def _no_claims() -> None:
    spend.reset()


def _refused_children(cluster: Cluster) -> list[str]:
    return [n for n, c in sorted(cluster.children.items()) if c["status"].get("spendLimit")]


async def test_group_limit_holds_back_replicas_without_spinning(cluster: Cluster) -> None:
    # Offers cost 0.1, 0.2 and 0.3.
    cluster.spec["maxHourlyCostUSD"] = 0.35
    await cluster.tick(4)
    assert len(cluster.world.rentals) == 2
    assert _refused_children(cluster) == ["g-2"]
    assert cluster.status["phase"] == "Degraded"
    assert "spend limit refuses launches of 1 replicas, g-2: offer 3" in cluster.status["message"]
    assert "VastInstanceGroup g costs $0.300/h of at most $0.350/h" in cluster.status["message"]
    children, creates = set(cluster.children), cluster.world.creates()
    await cluster.tick(3)
    assert set(cluster.children) == children
    assert cluster.world.creates() == creates

    cluster.spec["maxHourlyCostUSD"] = 1.0
    await cluster.tick(3)
    assert cluster.status["phase"] == "Ready"
    assert len(cluster.world.rentals) == 3


async def test_group_limit_ignores_other_rentals(cluster: Cluster) -> None:
    cluster.world.manual_rental("made by hand")
    cluster.spec["maxHourlyCostUSD"] = 0.6
    await cluster.start()


async def test_group_limit_can_be_changed_and_removed(cluster: Cluster) -> None:
    await cluster.start()
    surges = [c["spec"]["surge"] for c in cluster.children.values()]
    assert all("maxHourlyCostUSD" not in s for s in surges)
    cluster.spec["maxHourlyCostUSD"] = 7
    await cluster.tick()
    assert {c["spec"]["surge"]["maxHourlyCostUSD"] for c in cluster.children.values()} == {7}
    del cluster.spec["maxHourlyCostUSD"]
    await cluster.tick()
    assert all("maxHourlyCostUSD" not in c["spec"]["surge"] for c in cluster.children.values())


async def test_group_rollout_at_a_full_budget_keeps_every_replica(cluster: Cluster) -> None:
    before = await cluster.start()
    cluster.spec["maxHourlyCostUSD"] = 0.6
    cluster.spec["templateRef"] = {"name": "media-5090", "version": "0.0.2"}
    await cluster.tick(4)
    assert cluster.ids() == before
    assert cluster.min_serving == 3
    assert cluster.status["phase"] != "Degraded"
    assert "spend limit refuses" in cluster.status["message"]
    cluster.spec["maxHourlyCostUSD"] = 5.0
    await cluster.tick(14)
    assert cluster.versions() == ["0.0.2"] * 3
    assert cluster.min_serving == 3


async def test_group_counts_replacements_in_flight(cluster: Cluster) -> None:
    ids = await cluster.start()
    children = sorted(cluster.children.items())
    extra = cluster.world.manual_rental("label lost", 77)
    children[0][1]["status"]["rolloverInstanceId"] = extra
    uids, rentals = surge.members(NS, "g")
    assert uids == {c["metadata"]["uid"] for _, c in children}
    assert rentals == {*ids, extra}
    own = {labels.owner_uid(cluster.world.rentals[i]["label"]) for i in ids if i}
    assert own == uids

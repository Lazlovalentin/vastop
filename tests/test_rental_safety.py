"""Launch timeouts, failed machines and exclusions together."""

# ruff: noqa: F811 -- the imported fixture and the arguments share a name
from __future__ import annotations

from typing import Any

import kopf
import pytest

from tests.test_launch_timeout import ALWAYS, _stuck, _tick, _watch
from tests.test_operations import NS, World, world  # noqa: F401
from vastai_operator import resolver
from vastai_operator.handlers import group, instance


def _remembered(world: World) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = world.k8s.objects[("vastorders", "ord")]["status"].get(
        "failedMachines", []
    )
    return entries


async def test_a_launch_timeout_marks_the_machine(world: World) -> None:
    await _stuck(world, ALWAYS)
    machine = world.status["machineId"]
    await world.run(instance.sync_status)
    assert world.status["machineId"] != machine
    assert [e["machineId"] for e in _remembered(world)] == [machine]
    assert "not running within 1800s" in _remembered(world)[0]["reason"]


async def test_a_vastalert_recreate_marks_the_machine(world: World) -> None:
    await _stuck(world)
    machine = world.status["machineId"]
    assert await _tick(world) == {"LaunchTimedOut"}
    assert _remembered(world) == []
    await _watch({})
    assert [e["machineId"] for e in _remembered(world)] == [machine]
    assert _remembered(world)[0]["reason"] == "LaunchTimedOut"


@pytest.mark.parametrize(
    "placement",
    [
        {"excludeMachines": [10]},
        {"excludeHosts": [100]},
        {"excludeMachines": [10], "region": "no-such-region"},
    ],
)
def test_an_exclusion_holds_for_offers_published_before_it(
    world: World, monkeypatch: pytest.MonkeyPatch, placement: dict[str, Any]
) -> None:
    world.k8s.objects[("vastorders", "ord")]["spec"] = {"placement": placement}
    assert [p.offer_id for p in resolver.fetch_order_candidates(NS, "ord")] == [2, 3]
    with pytest.raises(kopf.TemporaryError, match="no longer available"):
        resolver.fetch_order_candidates(NS, "ord", offer_id=1)
    monkeypatch.setattr(group, "_custom", lambda: world.k8s)
    pool = group._order_pool(NS, "ord")
    assert pool is not None and pool.ids == [2, 3]


@pytest.mark.parametrize("key", ["excludeMachines", "excludeHosts"])
def test_an_offer_of_an_unknown_machine_is_not_rented(world: World, key: str) -> None:
    order = world.k8s.objects[("vastorders", "ord")]
    order["status"]["matchingOffers"][0] = {"id": 1, "pricePerHour": 0.1}
    assert resolver.fetch_order_pick(NS, "ord").offer_id == 1
    order["spec"] = {"placement": {key: [77]}}
    assert resolver.fetch_order_pick(NS, "ord").offer_id == 2

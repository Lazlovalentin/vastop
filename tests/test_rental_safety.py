"""Launch timeouts, failed machines and exclusions together."""

# ruff: noqa: F811 -- the imported fixture and the arguments share a name
from __future__ import annotations

from typing import Any

import kopf
import pytest

from tests.test_launch_timeout import ALWAYS, _stuck, _tick, _watch
from tests.test_operations import NS, World, logger, world  # noqa: F401
from tests.test_spend import _no_claims, limit  # noqa: F401
from vastai_operator import resolver
from vastai_operator.handlers import alert, group, instance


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


# ---------- with a spend limit ----------


def _same_machine(world: World, *offers: int) -> None:
    """Put these offers on machine 10, the one of offer 1."""
    for offer in world.k8s.objects[("vastorders", "ord")]["status"]["matchingOffers"]:
        if offer["id"] in offers:
            offer["machineId"] = 10


async def test_a_launch_timeout_does_not_leave_the_machine_for_too_expensive_ones(
    world: World, limit: Any
) -> None:
    """The only offer that fits is on the machine that does not come up."""
    await _stuck(world, ALWAYS)
    rental = world.status["instanceId"]
    _same_machine(world, 2)
    world.k8s.objects[("vastorders", "ord")]["status"]["matchingOffers"][2]["pricePerHour"] = 9.0
    limit(1.0)
    await world.run(instance.sync_status)
    assert world.status["instanceId"] == rental
    assert list(world.rentals) == [rental]
    assert "offer 3 at $9.000/h" in world.status["spendLimit"]["message"]
    assert _remembered(world) == []


@pytest.mark.parametrize("ceiling", [None, 100.0])
async def test_a_failed_machine_is_left_also_under_a_limit(
    world: World, limit: Any, ceiling: float | None
) -> None:
    """The Order learns of the failure after the offers under the limit are chosen."""
    limit(ceiling)
    await world.launch()
    assert world.status["machineId"] == 10
    _same_machine(world, 2)
    world.status["phase"] = "Failed"
    world.status["message"] = "Container failed to start"
    assert await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=world.obj, logger=logger
    )
    assert world.status["machineId"] == 30


async def test_a_vastalert_keeps_a_late_rental_when_nothing_else_fits(
    world: World, limit: Any
) -> None:
    await _stuck(world)
    rental = world.status["instanceId"]
    assert await _tick(world) == {"LaunchTimedOut"}
    _same_machine(world, 2)
    world.k8s.objects[("vastorders", "ord")]["status"]["matchingOffers"][2]["pricePerHour"] = 9.0
    limit(1.0)
    with pytest.raises(kopf.TemporaryError, match="offer 3 at"):
        await alert._do_recreate(
            namespace=NS, instance_name="inst", instance_obj=world.obj, logger=logger
        )
    assert list(world.rentals) == [rental]

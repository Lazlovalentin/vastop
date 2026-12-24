"""Offers with a smaller disk than the template asks for: Vast.ai would rent the
machine and cut the disk without an error."""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import contextlib
import time
from typing import Any

import kopf
import pytest

from tests.test_operations import BLUE_GREEN, NS, SPEC, World, world  # noqa: F401
from tests.test_spend import (  # noqa: F401
    DESTROY_FIRST,
    _drift,
    _no_claims,
    _prepare,
    _serving,
    limit,
)
from vastai_operator import resolver
from vastai_operator.handlers import instance


def _disks(world: World, *sizes: float | None) -> None:
    """Disk of each offer the Order lists; the template asks for 10 GB."""
    offers = world.k8s.objects[("vastorders", "ord")]["status"]["matchingOffers"]
    for offer, size in zip(offers, sizes, strict=True):
        offer.pop("diskSpace", None)
        if size is not None:
            offer["diskSpace"] = size


def _offers(min_disk_gb: float = 10, **kwargs: Any) -> list[int]:
    picks = resolver.fetch_order_candidates(NS, "ord", min_disk_gb=min_disk_gb, **kwargs)
    return [p.offer_id for p in picks]


def test_offers_with_a_small_disk_are_dropped(world: World) -> None:
    _disks(world, 9.9, 10, None)
    assert _offers() == [2, 3], "an exact fit and an unknown disk pass"
    assert _offers(min_disk_gb=0) == [1, 2, 3]


def test_a_pin_with_a_small_disk_uses_the_pool(world: World) -> None:
    _disks(world, 5, 50, 50)
    assert _offers(offer_id=1) == [2, 3]
    assert _offers(offer_id=1, exclude={2}) == [3], "2 is held by a sibling"
    assert _offers(offer_id=3) == [3]


def test_the_error_names_both_sizes(world: World) -> None:
    _disks(world, 5, 46.8, 200)
    with pytest.raises(resolver.DiskTooSmall, match=r"disk of 120 GB.*has 46\.8 GB.*at least 120"):
        _offers(min_disk_gb=120, exclude={3})


def test_no_offers_at_all_is_not_a_disk_problem(world: World) -> None:
    _disks(world, 5, 5, 5)
    with pytest.raises(kopf.TemporaryError, match="no usable") as caught:
        _offers(exclude={1, 2, 3})
    assert not isinstance(caught.value, resolver.DiskTooSmall)


async def test_a_launch_skips_a_small_disk(world: World) -> None:
    _disks(world, 5, 50, 50)
    await world.launch()
    assert world.status["offerId"] == 2
    assert world.creates() == 1


async def test_nothing_is_rented_when_every_disk_is_small(world: World) -> None:
    _disks(world, 5, 6, 7)
    with pytest.raises(resolver.DiskTooSmall):
        await world.launch()
    assert world.creates() == 0
    assert "Not launched" in world.status["message"]
    assert "7.0 GB" in world.status["message"]


@DESTROY_FIRST
@pytest.mark.parametrize("ceiling", [None, 100.0])
async def test_a_rental_is_not_given_up_for_a_small_disk(
    world: World, limit: Any, replace: Any, ceiling: float | None
) -> None:
    iid = await _serving(world)
    _prepare(world, replace)
    limit(ceiling)
    _disks(world, 5, 5)
    with contextlib.suppress(kopf.TemporaryError):
        await replace(world, iid)
    assert world.destroys() == []
    assert world.creates() == 1
    assert world.status["instanceId"] == iid


@DESTROY_FIRST
async def test_a_replacement_takes_the_offer_with_enough_disk(
    world: World, replace: Any
) -> None:
    iid = await _serving(world)
    _prepare(world, replace)
    _disks(world, 5, 50)
    await replace(world, iid)
    assert world.destroys() == [iid]
    assert world.status["offerId"] == 3


async def test_a_kept_rental_says_why(world: World) -> None:
    iid = await _serving(world)
    _disks(world, 5, 5)
    await _drift(world, iid)
    assert "disk of 10 GB" in world.status["replacementWait"]
    assert world.status["phase"] == "Running", "the rental is still mirrored"


async def test_a_blue_green_update_waits_for_enough_disk(world: World) -> None:
    world.obj["spec"] = dict(BLUE_GREEN)
    iid = await world.launch()
    _disks(world, 5, 5, 5)
    world.edit_template()
    await world.run(instance.sync_status)
    assert world.status["instanceId"] == iid
    assert not world.status.get("rolloverInstanceId")
    assert "disk of 10 GB" in world.status["replacementWait"]


async def test_an_expiring_rental_says_why_it_has_no_replacement(world: World) -> None:
    world.obj["spec"] = {**SPEC, "rollover": {"requireHealthy": False}}
    iid = await world.launch()
    world.rentals[iid]["end_date"] = time.time() + 300
    _disks(world, 5, 5, 5)
    await world.run(instance.sync_status)
    assert list(world.rentals) == [iid]
    assert "no replacement" in world.status["replacementWait"]
    _disks(world, 5, 50, 5)
    await world.run(instance.sync_status)
    assert len(world.rentals) == 2
    assert world.status["rolloverOfferId"] == 2

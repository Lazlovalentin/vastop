"""Spend limits: launches run against the real SDK over HTTP (fakevast)."""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime as dt
import time
from typing import Any

import kopf
import pytest

from tests.test_operations import (  # noqa: F401 -- fixture
    BLUE_GREEN,
    NS,
    REF,
    SPEC,
    World,
    logger,
    world,
)
from vastai_operator import operations, spend, surge, vast_client
from vastai_operator.config import OperatorConfig
from vastai_operator.handlers import alert, instance
from vastai_operator.launcher import LaunchError, launch_instance
from vastai_operator.operations import Journal, Ref
from vastai_operator.problems import SPEND_LIMIT_REACHED, current_problems
from vastai_operator.resolver import OrderPick
from vastai_operator.vast_client import VastClient

RESTART = {**SPEC, "restartPolicy": "Always", "restartGraceSeconds": 0,
           "minRestartIntervalSeconds": 0}


@pytest.fixture(autouse=True)
def _no_claims() -> None:
    spend.reset()


@pytest.fixture
def limit(monkeypatch: pytest.MonkeyPatch) -> Any:
    def _set(amount: float | None) -> None:
        monkeypatch.setattr(
            spend, "CONFIG", dataclasses.replace(spend.CONFIG, max_hourly_cost_usd=amount)
        )
    return _set


def _foreign(world: World, price: float, offer: int = 99) -> int:
    iid = world.manual_rental("made by hand", offer)
    world.rentals[iid]["dph_total"] = price
    return iid


def _offers(world: World, *prices: float) -> None:
    """Replace what the Order found; the ids start at 11."""
    status = world.k8s.objects[("vastorders", "ord")]["status"]
    status["matchingOffers"] = [
        {"id": i, "pricePerHour": p, "machineId": i * 10, "hostId": i * 100,
         "storageCostPerGBMonth": 0.0}
        for i, p in enumerate(prices, 11)
    ]
    for i, p in enumerate(prices, 11):
        world.vast.add_offer({"id": i, "dph_total": p})


def _pick(
    offer: int = 1, price: float = 1.0, bid: float | None = None, storage: float | None = 0.0
) -> OrderPick:
    return OrderPick(
        name="ord", generation=1, offer_id=offer, price_per_hour=price,
        rental_type="on-demand" if bid is None else "interruptible", bid_price_per_hour=bid,
        storage_cost=storage,
    )


def _refusal(world: World) -> str:
    assert SPEND_LIMIT_REACHED in current_problems(world.status)
    return str(world.status["spendLimit"]["message"])


async def _recreate(world: World) -> Any:
    return await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=world.obj, logger=logger
    )


# ---------- numbers ----------


def test_committed_cost_ignores_what_is_not_a_price() -> None:
    rows = [{"dph_total": p} for p in (0.5, "0.25", None, "x", float("nan"), -1)] + [{}]
    assert spend.committed_cost(rows) == 0.75


def test_a_bid_costs_the_bid() -> None:
    assert spend.offer_price(_pick(price=1.0), 10) == 1.0
    assert spend.offer_price(_pick(price=1.0, bid=0.4), 10) == 0.4
    unknown = dataclasses.replace(_pick(), rental_type="interruptible")
    assert spend.offer_price(unknown, 10) is None
    assert spend.offer_price(_pick(price=0.0), 10) is None


@pytest.mark.parametrize(("raw", "value"), [("", None), (" ", None), ("12.5", 12.5)])
def test_limit_from_env(monkeypatch: pytest.MonkeyPatch, raw: str, value: float | None) -> None:
    monkeypatch.setenv("VAST_MAX_HOURLY_COST_USD", raw)
    assert OperatorConfig.from_env().max_hourly_cost_usd == value


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "$5"])
def test_a_meaningless_limit_does_not_start(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("VAST_MAX_HOURLY_COST_USD", raw)
    with pytest.raises(ValueError, match=r"VAST_MAX_HOURLY_COST_USD|could not convert"):
        OperatorConfig.from_env()


# ---------- a first launch ----------


async def test_no_limit_reads_and_refuses_nothing(world: World) -> None:
    _foreign(world, 1000.0)
    await world.launch()
    assert "spendLimit" not in world.status
    assert not spend._claims


async def test_rentals_of_others_count_and_the_launch_follows_when_there_is_room(
    world: World, limit: Any
) -> None:
    limit(1.0)
    foreign = _foreign(world, 0.95)
    with pytest.raises(spend.SpendLimitReached):
        await world.run(instance.on_create)
    assert world.creates() == 0
    assert _refusal(world) == (
        "offer 1 at $0.100/h not rented: "
        "the Vast.ai account costs $0.950/h of at most $1.000/h"
    )
    assert world.status["message"] == f"Not launched: {_refusal(world)}"
    assert "operation" not in world.status
    assert SPEND_LIMIT_REACHED in world.status["lastEvents"]

    del world.rentals[foreign]
    await world.launch()
    assert SPEND_LIMIT_REACHED not in current_problems(world.status)
    assert not world.status.get("spendLimit")


async def test_the_limit_gives_way_a_little(world: World, limit: Any) -> None:
    limit(1.0)
    _foreign(world, 0.915)
    await world.launch()


async def test_a_later_cheaper_offer_is_taken(world: World, limit: Any) -> None:
    """Placement ranks before price; skipped offers are not attempts."""
    limit(1.0)
    _offers(world, 5.0, 4.0, 3.0, 2.0, 0.5)
    await world.launch()
    assert world.status["offerId"] == 15
    assert world.creates() == 1


async def test_the_message_names_the_cheapest_refused_offer(world: World, limit: Any) -> None:
    limit(1.0)
    _offers(world, 5.0, 2.0, 3.0)
    with pytest.raises(spend.SpendLimitReached, match=r"offer 12 at \$2\.000/h"):
        await world.run(instance.on_create)


async def test_an_offer_without_a_price_is_refused(world: World, limit: Any) -> None:
    limit(1.0)
    _offers(world, 0.0)
    with pytest.raises(spend.SpendLimitReached, match="offer 11 without a price"):
        await world.run(instance.on_create)


async def test_a_rental_without_a_price_refuses(world: World, limit: Any) -> None:
    limit(100.0)
    iid = _foreign(world, 1.0)
    world.rentals[iid]["dph_total"] = None
    with pytest.raises(spend.SpendLimitReached, match=rf"instances \[{iid}\] have no price"):
        await world.run(instance.on_create)
    assert world.creates() == 0


async def test_an_unreadable_inventory_refuses(
    world: World, limit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit(100.0)

    async def _down(self: Any, **_: Any) -> Any:
        raise vast_client.VastAPIError("listing failed")

    monkeypatch.setattr(VastClient, "list_instances", _down)
    with pytest.raises((vast_client.VastAPIError, kopf.TemporaryError)):
        await world.run(instance.on_create)
    assert world.creates() == 0


async def test_vast_and_the_limit_refuse(world: World, limit: Any) -> None:
    limit(1.0)
    _offers(world, 0.5, 4.0)
    world.vast.faults.create_status = [400]
    with pytest.raises(kopf.TemporaryError, match=r"offer 11: .*offer 12 at \$4\.000/h"):
        await world.run(instance.on_create)
    # The rejected offer gave its room back.
    assert not spend._claims


async def test_at_most_three_offers_are_asked_for(world: World, limit: Any) -> None:
    limit(1.0)
    _offers(world, 0.1, 0.1, 0.1, 0.1)
    world.vast.faults.create_status = [400] * 4
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    assert world.creates() == 3


# ---------- two launches at once, crashes ----------


def _second(world: World) -> Journal:
    world.k8s.add("vastinstances", "two", spec=dict(SPEC))
    return Journal(Ref(NS, "two", "uid-two"), operations.SERVING, {})


async def test_two_launches_do_not_share_the_same_room(world: World, limit: Any) -> None:
    limit(0.5)
    _offers(world, 0.4, 0.4)
    first = Journal(REF, operations.SERVING, {})
    results = await asyncio.gather(
        launch_instance(SPEC, NS, journal=first),
        launch_instance(SPEC, NS, journal=_second(world)),
        return_exceptions=True,
    )
    assert sorted(type(r).__name__ for r in results) == ["LaunchResult", "SpendLimitReached"]
    assert len(world.rentals) == 1


async def test_a_listed_rental_is_not_counted_twice(world: World, limit: Any) -> None:
    limit(0.8)
    _offers(world, 0.4, 0.4)
    await launch_instance(SPEC, NS, journal=Journal(REF, operations.SERVING, {}))
    await launch_instance(SPEC, NS, journal=_second(world), exclude_offers={11})
    assert len(world.rentals) == 2


async def test_a_lost_status_does_not_bend_the_count(world: World, limit: Any) -> None:
    limit(0.5)
    _offers(world, 0.4, 0.4)
    await world.run(instance.on_create, crash=True)
    assert "instanceId" not in world.status
    # A new process knows no claims, but the account lists the rental.
    spend.reset()
    with pytest.raises(spend.SpendLimitReached, match=r"costs \$0\.400/h"):
        await launch_instance(SPEC, NS, journal=_second(world), exclude_offers={11})
    await world.run(instance.on_create)
    assert list(world.rentals) == [world.status["instanceId"]]


async def test_an_unanswered_create_keeps_its_room_until_it_is_settled(
    world: World, limit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit(0.5)
    _offers(world, 0.4, 0.4)
    world.vast.faults.create_status = [500]
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    assert not world.rentals
    with pytest.raises(spend.SpendLimitReached):
        await launch_instance(SPEC, NS, journal=_second(world))
    now = time.monotonic()
    monkeypatch.setattr(spend.time, "monotonic", lambda: now + 10_000)
    del world.k8s.objects[("vastinstances", "two")]
    await launch_instance(SPEC, NS, journal=_second(world))


# ---------- paths that destroy first ----------


async def _restart(world: World, iid: int) -> None:
    world.rentals[iid]["actual_status"] = "exited"
    # The first tick sees the stop, the second one acts on it.
    await world.run(instance.sync_status)
    if world.status.get("instanceId") == iid:
        await world.run(instance.sync_status)


async def _drift(world: World, iid: int) -> None:
    world.edit_template()
    await world.run(instance.sync_status)


async def _ref_change(world: World, iid: int) -> None:
    world.k8s.add(
        "vasttemplates", "tmpl2", spec={"image": "w:v2", "diskGB": 10, "runtype": "ssh"},
        status={"phase": "Ready", "vastTemplateHash": "hash-9", "syncedGeneration": 1},
    )
    world.obj["spec"]["templateRef"] = {"name": "tmpl2"}
    change = kopf.DiffItem("change", ("spec", "templateRef", "name"), "tmpl", "tmpl2")
    await world.run(instance.on_update, diff=(change,))


async def _alert(world: World, iid: int) -> None:
    await _recreate(world)


DESTROY_FIRST = pytest.mark.parametrize("replace", [_restart, _drift, _ref_change, _alert])


async def _serving(world: World) -> int:
    world.obj["spec"] = dict(RESTART)
    iid = await world.launch()
    del world.obj["spec"]["restartPolicy"]
    # The next search no longer finds the rented offer.
    status = world.k8s.objects[("vastorders", "ord")]["status"]
    status["matchingOffers"].pop(0)
    status["cheapestOfferId"] = 2
    vast_client._inventory.clear()
    return iid


def _prepare(world: World, replace: Any) -> None:
    """VastAlert leaves an instance alone that restarts itself."""
    if replace is not _alert:
        world.obj["spec"]["restartPolicy"] = "Always"


@DESTROY_FIRST
async def test_a_refusal_comes_before_the_destroy(
    world: World, limit: Any, replace: Any
) -> None:
    iid = await _serving(world)
    _prepare(world, replace)
    limit(1.0)
    _foreign(world, 5.0)
    with contextlib.suppress(kopf.TemporaryError):
        await replace(world, iid)
    assert world.destroys() == []
    assert world.creates() == 1
    assert world.status["instanceId"] == iid
    assert "costs $5.000/h of at most $1.000/h" in _refusal(world)


@DESTROY_FIRST
async def test_a_replacement_at_a_full_budget_works(
    world: World, limit: Any, replace: Any
) -> None:
    iid = await _serving(world)
    _prepare(world, replace)
    # Offer 2 costs 0.2; the old rental frees 0.1 of the full 1.0.
    limit(1.1)
    _foreign(world, 0.9)
    await replace(world, iid)
    assert world.destroys() == [iid]
    assert world.status["instanceId"] != iid
    assert not world.status.get("spendLimit")


@DESTROY_FIRST
async def test_an_order_without_offers_keeps_the_rental(
    world: World, limit: Any, replace: Any
) -> None:
    iid = await _serving(world)
    _prepare(world, replace)
    limit(100.0)
    world.k8s.objects[("vastorders", "ord")]["status"] = {"matchingOffers": []}
    try:
        await replace(world, iid)
    except kopf.TemporaryError as exc:
        assert "keeping the rental" in str(exc)
    assert world.destroys() == []
    assert world.status["instanceId"] == iid


async def test_same_price_replaces_far_above_the_limit(world: World, limit: Any) -> None:
    """The limit was lowered: nothing new, but what runs can be repaired."""
    iid = await world.launch()
    _offers(world, 0.1)
    limit(0.05)
    _foreign(world, 5.0)
    await _recreate(world)
    assert world.destroys() == [iid]
    assert len(world.rentals) == 2


async def test_the_freed_room_waits_for_a_retry(world: World, limit: Any) -> None:
    iid = await world.launch()
    _offers(world, 0.4)
    limit(0.5)
    world.rentals[iid]["dph_total"] = 0.4
    world.vast.faults.create_status = [400]
    with pytest.raises(kopf.TemporaryError):
        await _recreate(world)
    assert world.destroys() == [iid]
    # Nobody else gets it, and the owner does, even without the old rental.
    with pytest.raises(spend.SpendLimitReached):
        await launch_instance(SPEC, NS, journal=_second(world))
    limit(0.1)
    await launch_instance(SPEC, NS, journal=Journal(REF, operations.SERVING, world.status))
    assert len(world.rentals) == 1


async def test_a_reservation_counts_only_what_it_adds(world: World, limit: Any) -> None:
    """Between check and destroy the old rental is listed and counted once."""
    iid = await _serving(world)
    limit(1.0)
    client = VastClient(api_key="k", owner_uid=REF.uid)
    mine = await spend.open_budget(client, SPEC, Journal(REF, operations.SERVING, world.status))
    assert (mine.replaces, mine.freed) == (iid, 0.1)
    mine.reserve([_pick(price=0.3), _pick(price=0.2)], 10)
    other = await spend.open_budget(client, SPEC, _second(world))
    assert other.fits(_pick(price=0.7), 10)
    assert not other.fits(_pick(price=0.75), 10)
    assert "costs $0.300/h" in str(other.refusal)
    assert mine.claim(_pick(price=0.2), 10)
    assert spend._claims[REF.uid].cost == 0.3, "the reservation is not given up early"


async def test_a_launch_that_was_not_sent_gives_its_room_back(
    world: World, limit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vastai_operator.leadership import NotSentError

    async def _not_sent(*_: Any, **__: Any) -> Any:
        raise NotSentError("lost the lease")

    limit(1.0)
    monkeypatch.setattr(VastClient, "create_instance", _not_sent)
    with pytest.raises(NotSentError):
        await launch_instance(SPEC, NS, journal=Journal(REF, operations.SERVING, {}))
    assert not spend._claims


async def test_two_keys_of_one_account_share_claims(world: World, limit: Any) -> None:
    limit(0.5)
    first = await spend.open_budget(
        VastClient(api_key="k"), SPEC, Journal(REF, operations.SERVING, {})
    )
    first.reserve([_pick(price=0.5)], 10)
    second = await spend.open_budget(VastClient(api_key="b"), SPEC, _second(world))
    assert not second.fits(_pick(price=0.4), 10)


# ---------- the disk is part of the price ----------


def test_the_disk_of_the_template_is_part_of_the_price() -> None:
    """Numbers of a real offer: $0.36 with 5 GB is $0.397 with 200 GB."""
    pick = _pick(price=0.36 + 0.4 / 3 * 5 / 720, storage=0.4 / 3)
    assert spend.offer_price(pick, 200) == pytest.approx(0.397037, abs=1e-6)
    assert spend.offer_price(pick, 1) == pick.price_per_hour
    bid = _pick(bid=0.24, storage=0.24)
    assert spend.offer_price(bid, 200) == pytest.approx(0.306667, abs=1e-6)
    assert spend.offer_price(_pick(storage=None), 200) is None


def _dear_disks(world: World) -> None:
    """The 10 GB of the template add $0.50 per hour to every offer."""
    for offer in world.k8s.objects[("vastorders", "ord")]["status"]["matchingOffers"]:
        offer["storageCostPerGBMonth"] = 72.0
        world.vast.offers[offer["id"]]["storage_cost"] = 72.0


async def test_a_launch_is_checked_with_its_disk(world: World, limit: Any) -> None:
    _dear_disks(world)
    limit(0.65)
    result = await launch_instance(SPEC, NS, journal=Journal(REF, operations.SERVING, {}))
    assert world.rentals[result.instance_id]["dph_total"] == pytest.approx(0.6)
    with pytest.raises(spend.SpendLimitReached, match="costs"):
        await launch_instance(SPEC, NS, journal=_second(world))


@DESTROY_FIRST
async def test_a_disk_over_the_limit_keeps_the_rental(
    world: World, limit: Any, replace: Any
) -> None:
    iid = await _serving(world)
    _prepare(world, replace)
    _dear_disks(world)
    limit(0.35)
    with contextlib.suppress(kopf.TemporaryError):
        await replace(world, iid)
    assert world.destroys() == []
    assert "offer 2 at $0.700/h not rented" in _refusal(world)


# ---------- an operator that takes over ----------


async def test_a_new_leader_counts_launches_that_are_not_listed_yet(
    world: World, limit: Any
) -> None:
    limit(0.35)
    await world.run(instance.on_create, crash=True)
    assert world.status["operation"]["costPerHour"] == pytest.approx(0.1)
    rental = world.rentals.popitem()  # Vast.ai does not list it yet
    spend.reset()  # the process that knew about it is gone
    vast_client._inventory.clear()

    async def spent() -> str:
        budget = await spend.open_budget(VastClient(api_key="k"), SPEC, _second(world))
        assert not budget.fits(_pick(price=0.3), 10)
        return str(budget.refusal)

    assert "costs $0.100/h" in await spent()
    world.rentals[rental[0]] = rental[1]
    vast_client._inventory.clear()
    assert "costs $0.100/h" in await spent(), "listed now: counted once"

    world.rentals.clear()
    vast_client._inventory.clear()
    for bad in (None, -5, "a lot", float("nan")):
        world.status["operation"]["costPerHour"] = bad
        assert "has no price" in await spent()
    world.status["operation"]["startedAt"] = "2020-01-01T00:00:00+00:00"
    budget = await spend.open_budget(VastClient(api_key="k"), SPEC, _second(world))
    assert budget.fits(_pick(price=0.3), 10), "too old to be on its way"


async def test_a_launch_settled_while_the_budget_is_read_counts(
    world: World, monkeypatch: pytest.MonkeyPatch, limit: Any
) -> None:
    limit(0.35)
    await world.run(instance.on_create, crash=True)
    rental = world.rentals.popitem()
    vast_client._inventory.clear()
    client = VastClient(api_key="k")
    await client.list_instances()  # a listing without the rental is cached
    spend.reset()
    read = spend.recorded_launches

    async def settled_right_after() -> Any:
        found = await read()
        world.rentals[rental[0]] = rental[1]
        world.status["operation"] = None
        return found

    async def settled_right_before() -> Any:
        world.rentals[rental[0]] = rental[1]
        world.status["operation"] = None
        return await read()

    for settled in (settled_right_after, settled_right_before):
        monkeypatch.setattr(spend, "recorded_launches", settled)
        budget = await spend.open_budget(client, SPEC, _second(world))
        assert not budget.fits(_pick(price=0.3), 10)


async def test_a_recorded_launch_of_another_group_does_not_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(surge, "_list_siblings", lambda *_: [])
    await world.run(instance.on_create, crash=True)
    world.rentals.clear()
    spend.reset()
    vast_client._inventory.clear()
    spec = {**SPEC, "surge": {"group": "g", "maxSurge": 1, "maxHourlyCostUSD": 0.35}}
    budget = await spend.open_budget(VastClient(api_key="k"), spec, _second(world))
    assert budget.fits(_pick(price=0.35), 10)


# ---------- replacements that run next to the old rental ----------


async def test_blue_green_at_a_full_budget_keeps_the_serving_rental(
    world: World, limit: Any
) -> None:
    world.obj["spec"] = dict(BLUE_GREEN)
    iid = await world.launch()
    limit(0.25)
    world.edit_template()
    await world.run(instance.sync_status)
    assert list(world.rentals) == [iid]
    assert "costs $0.100/h of at most $0.250/h" in _refusal(world)
    limit(0.5)
    await world.run(instance.sync_status)
    assert len(world.rentals) == 2
    assert not world.status.get("spendLimit")


async def test_a_refused_rollover_is_loud(
    world: World, limit: Any, caplog: pytest.LogCaptureFixture
) -> None:
    world.obj["spec"] = {**SPEC, "rollover": {"requireHealthy": False}}
    iid = await world.launch()
    world.rentals[iid]["end_date"] = time.time() + 300
    limit(0.25)
    await world.run(instance.sync_status)
    assert list(world.rentals) == [iid]
    assert "The rental ends at" in _refusal(world)
    assert "its worker is lost then" in _refusal(world)
    assert "no replacement" in world.status["replacementWait"]
    assert any(r.levelname == "ERROR" and "without a replacement" in r.message
               for r in caplog.records)
    limit(0.5)
    await world.run(instance.sync_status)
    assert len(world.rentals) == 2
    assert not world.status.get("spendLimit")


# ---------- showing it ----------


async def test_an_old_refusal_is_removed(world: World) -> None:
    await world.launch()
    recent = dt.datetime.now(dt.UTC)
    world.status["spendLimit"] = {"message": "m", "refusedAt": recent.isoformat()}
    await world.run(instance.sync_status)
    assert world.status["spendLimit"]
    old = recent - dt.timedelta(seconds=instance.SPEND_LIMIT_STALE_SECONDS + 1)
    world.status["spendLimit"]["refusedAt"] = old.isoformat()
    await world.run(instance.sync_status)
    assert not world.status.get("spendLimit")


async def test_the_event_carries_the_numbers_and_is_sent_once(
    world: World, limit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        instance.kopf, "event", lambda _o, *, type, reason, message: sent.append((reason, message))
    )
    iid = await _serving(world)
    world.obj["spec"]["restartPolicy"] = "Always"
    limit(1.0)
    _foreign(world, 5.0)
    await _drift(world, iid)
    await world.run(instance.sync_status)
    refusals = [m for reason, m in sent if reason == SPEND_LIMIT_REACHED]
    assert len(refusals) == 1
    assert "The rental is kept instead of replaced: offer" in refusals[0]


def test_a_refusal_alone_does_not_make_an_alert_recreate() -> None:
    assert not alert._still_broken({"phase": "Running", "spendLimit": {"message": "m"}})


def test_launch_error_stays_apart() -> None:
    assert not issubclass(spend.SpendLimitReached, (LaunchError, vast_client.VastAPIError))

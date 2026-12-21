"""O03: region placement, host spread and maxSurge (T03, T19).

Offers come from ``tests/fixtures/offers_rtx5090_anonymized.json``: 53 real
RTX 5090 search results with ids, hosts and machines remapped and no IPs.
Every test runs production code (placement, order handler, group reconcile,
surge gate); only the Vast.ai search and the k8s API are faked.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from pathlib import Path
from typing import Any

import kopf
import pytest

from vastai_operator import placement as pl
from vastai_operator import surge
from vastai_operator.placement import (
    REJECT_COUNTRY,
    REJECT_PRICE,
    REJECT_SUBDIVISION,
    REJECT_UNKNOWN,
    Placement,
    parse_location,
    place,
    place_with_fallback,
    spread_key,
)
from vastai_operator.vast_client import Offer, OfferFilters

from .test_group import FakeCustom, _child, _children, _group_cr, _Patch

FIXTURE = Path(__file__).parent / "fixtures" / "offers_rtx5090_anonymized.json"
RAW: list[dict[str, Any]] = json.loads(FIXTURE.read_text())
log = logging.getLogger("placement-test")


def _offers(raw: list[dict[str, Any]] | None = None) -> list[Offer]:
    return sorted((Offer.from_api(o) for o in (raw or RAW)), key=lambda o: o.dph_total)


def _offer(
    oid: int, price: float, geo: str | None, host: int = 1, machine: int | None = None
) -> Offer:
    return Offer.from_api(
        {
            "id": oid,
            "dph_total": price,
            "geolocation": geo,
            "host_id": host,
            "machine_id": machine if machine is not None else oid,
            "gpu_name": "RTX 5090",
            "num_gpus": 1,
        }
    )


# ---------- fixture sanity: the fields placement relies on are real ----------


def test_fixture_has_the_fields_placement_reads() -> None:
    assert len(RAW) == 53
    assert all("machine_id" in o and "host_id" in o for o in RAW)
    assert all(isinstance(o.get("geolocation"), str) for o in RAW)
    # Real data: several offers share one host -- the case spreadBy exists for.
    hosts = Counter(o["host_id"] for o in RAW)
    assert any(n > 1 for n in hosts.values())


def test_every_fixture_location_parses() -> None:
    parsed = [parse_location(o["geolocation"]) for o in RAW]
    assert all(country for country, _ in parsed)
    us = [sub for country, sub in parsed if country == "US"]
    assert us and all(us), "every US offer in the fixture names a known state"


def test_offer_carries_machine_and_host() -> None:
    offer = Offer.from_api(RAW[0])
    assert offer.machine_id == RAW[0]["machine_id"]
    assert offer.host_id == RAW[0]["host_id"]


# ---------- parse_location: missing fields are never guessed ----------


@pytest.mark.parametrize(
    ("geo", "expected"),
    [
        ("California, US", ("US", "CA")),
        ("New Jersey, US", ("US", "NJ")),
        ("Quebec, CA", ("CA", "QC")),
        ("British Columbia, CA", ("CA", "BC")),
        ("Czechia, CZ", ("CZ", None)),
        ("United Kingdom, GB", ("GB", None)),
        ("  Texas ,  us ", ("US", "TX")),
        ("US", ("US", None)),
        ("Atlantis, US", ("US", None)),  # unknown state: not guessed
        ("Somewhere", (None, None)),
        ("Paris, France", (None, None)),  # not a country code
        ("", (None, None)),
        (None, (None, None)),
    ],
)
def test_parse_location(geo: str | None, expected: tuple[str | None, str | None]) -> None:
    assert parse_location(geo) == expected


def test_offer_without_geolocation() -> None:
    raw = dict(RAW[0])
    raw.pop("geolocation")
    raw.pop("machine_id")
    raw.pop("host_id")
    offer = Offer.from_api(raw)
    assert offer.geolocation == "" and offer.machine_id is None and offer.host_id is None


def test_non_numeric_ids_are_dropped() -> None:
    offer = Offer.from_api({**RAW[0], "machine_id": "abc", "host_id": None})
    assert offer.machine_id is None and offer.host_id is None


# ---------- Placement.from_spec ----------


def test_region_preset_sets_countries_and_states() -> None:
    p = Placement.from_spec({"placement": {"region": "us-east"}})
    assert p.allowed_countries == {"US"}
    assert p.allowed_subdivisions is not None
    assert {"NJ", "NY", "PA", "VA"} <= p.allowed_subdivisions
    assert "CA" not in p.allowed_subdivisions


def test_explicit_lists_override_the_preset() -> None:
    p = Placement.from_spec(
        {
            "placement": {
                "region": "us-east",
                "allowedCountries": ["us", "ca"],
                "allowedSubdivisions": ["nj"],
            }
        }
    )
    assert p.allowed_countries == {"US", "CA"}
    assert p.allowed_subdivisions == {"NJ"}


def test_location_countries_is_the_default_country_limit() -> None:
    p = Placement.from_spec({"location": {"countries": ["DE", "FR"]}})
    assert p.allowed_countries == {"DE", "FR"}
    assert p.region is None


def test_no_placement_at_all_allows_everything() -> None:
    accepted, rejected = place(_offers(), Placement.from_spec({}))
    assert len(accepted) == 53 and not rejected


@pytest.mark.parametrize("key", ["region", "fallbackRegions"])
def test_unknown_region_is_an_error(key: str) -> None:
    value: Any = "mars" if key == "region" else ["us-east", "mars"]
    with pytest.raises(ValueError, match="mars"):
        Placement.from_spec({"placement": {key: value}})


def test_spread_by_ignores_unknown_fields() -> None:
    p = Placement.from_spec({"placement": {"spreadBy": ["hostId", "rackId", "machineId"]}})
    assert p.spread_by == ("hostId", "machineId")


# ---------- hard limits ----------


def test_forbidden_country_is_rejected() -> None:
    p = Placement.from_spec({"placement": {"allowedCountries": ["US"]}})
    accepted, rejected = place(_offers(), p)
    assert accepted and all(a.country == "US" for a in accepted)
    assert rejected[REJECT_COUNTRY] == sum(1 for o in RAW if not o["geolocation"].endswith(", US"))


def test_eu_region_on_real_offers() -> None:
    accepted, rejected = place(_offers(), Placement.from_spec({"placement": {"region": "eu"}}))
    countries = {a.country for a in accepted}
    assert countries == {"CZ", "FR", "IT", "GB", "RO", "ES", "SE", "DE"}
    assert rejected[REJECT_COUNTRY] == sum(
        1 for o in RAW if o["geolocation"].split(", ")[1] in {"US", "CA"}
    )


def test_us_east_vs_west_never_overlap() -> None:
    east, _ = place(_offers(), Placement.from_spec({"placement": {"region": "us-east"}}))
    west, _ = place(_offers(), Placement.from_spec({"placement": {"region": "us-west"}}))
    assert east and west
    assert not {a.raw.id for a in east} & {a.raw.id for a in west}
    assert {a.subdivision for a in east} <= set(pl._US_EAST)
    assert {a.subdivision for a in west} <= set(pl._US_WEST)


def test_us_regions_cover_every_state_once() -> None:
    regions = [set(pl._US_EAST), set(pl._US_CENTRAL), set(pl._US_WEST)]
    assert set().union(*regions) == set(pl.US_STATES.values())
    assert sum(len(r) for r in regions) == len(pl.US_STATES)


def test_subdivision_not_allowed() -> None:
    offers = [_offer(1, 0.3, "Texas, US"), _offer(2, 0.5, "New Jersey, US")]
    accepted, rejected = place(offers, Placement.from_spec({"placement": {"region": "us-east"}}))
    assert [a.raw.id for a in accepted] == [2]
    assert rejected == Counter({REJECT_SUBDIVISION: 1})


def test_unknown_state_is_rejected_when_states_matter() -> None:
    offers = [_offer(1, 0.3, "Atlantis, US"), _offer(2, 0.5, "New York, US")]
    accepted, rejected = place(offers, Placement.from_spec({"placement": {"region": "us-east"}}))
    assert [a.raw.id for a in accepted] == [2]
    assert rejected == Counter({REJECT_UNKNOWN: 1})


def test_missing_geolocation_rejected_when_countries_are_limited() -> None:
    offers = [_offer(1, 0.3, None), _offer(2, 0.5, "Germany, DE")]
    accepted, rejected = place(offers, Placement.from_spec({"placement": {"region": "eu"}}))
    assert [a.raw.id for a in accepted] == [2]
    assert rejected == Counter({REJECT_UNKNOWN: 1})


def test_missing_geolocation_allowed_without_limits() -> None:
    accepted, _ = place([_offer(1, 0.3, None)], Placement.from_spec({}))
    assert [a.raw.id for a in accepted] == [1]
    assert accepted[0].country is None


def test_unknown_location_reject_without_country_limits() -> None:
    offers = [_offer(1, 0.3, None), _offer(2, 0.4, "Atlantis, US"), _offer(3, 0.5, "Czechia, CZ")]
    accepted, rejected = place(
        offers, Placement.from_spec({"placement": {"unknownLocation": "reject"}})
    )
    assert [a.raw.id for a in accepted] == [3]
    assert rejected == Counter({REJECT_UNKNOWN: 2})


def test_budget_is_a_hard_limit() -> None:
    p = Placement.from_spec({"placement": {"maxHourlyCostUSD": 0.5}})
    accepted, rejected = place(_offers(), p)
    assert accepted and all(a.raw.dph_total <= 0.5 for a in accepted)
    assert rejected[REJECT_PRICE] == sum(1 for o in RAW if o["dph_total"] > 0.5)


# ---------- soft preferences ----------


def test_preferred_states_rank_first_then_price() -> None:
    offers = [
        _offer(1, 0.30, "Florida, US"),
        _offer(2, 0.50, "New Jersey, US"),
        _offer(3, 0.45, "New York, US"),
        _offer(4, 0.20, "Ohio, US"),
    ]
    p = Placement.from_spec(
        {"placement": {"region": "us-east", "preferredSubdivisions": ["NJ", "NY"]}}
    )
    accepted, _ = place(offers, p)
    assert [a.raw.id for a in accepted] == [3, 2, 4, 1]
    assert [a.preferred for a in accepted] == [True, True, False, False]


def test_preference_never_buys_above_budget() -> None:
    """T03: a more expensive preferred offer must not win over the budget."""
    offers = [_offer(1, 0.95, "New Jersey, US"), _offer(2, 0.40, "Ohio, US")]
    p = Placement.from_spec(
        {
            "placement": {
                "region": "us-east",
                "preferredSubdivisions": ["NJ"],
                "maxHourlyCostUSD": 0.90,
            }
        }
    )
    accepted, rejected = place(offers, p)
    assert [a.raw.id for a in accepted] == [2]
    assert rejected == Counter({REJECT_PRICE: 1})


# ---------- fallback regions (T19) ----------


def test_primary_region_wins_while_it_has_offers() -> None:
    p = Placement.from_spec({"placement": {"region": "us-east", "fallbackRegions": ["us-central"]}})
    outcome = place_with_fallback(_offers(), p)
    assert outcome.region_in_use == "us-east" and not outcome.fell_back
    assert all(a.subdivision in pl._US_EAST for a in outcome.accepted)


def test_region_outage_moves_to_the_first_fallback_with_offers() -> None:
    no_east = [o for o in RAW if parse_location(o["geolocation"])[1] not in pl._US_EAST]
    p = Placement.from_spec(
        {
            "placement": {
                "region": "us-east",
                "fallbackRegions": ["ca-east", "us-central", "us-west"],
            }
        }
    )
    outcome = place_with_fallback(_offers(no_east), p)
    assert outcome.fell_back and outcome.region_in_use == "ca-east"
    assert {a.country for a in outcome.accepted} == {"CA"}
    # The primary's rejections stay visible: why the move happened.
    assert outcome.rejected[REJECT_SUBDIVISION] + outcome.rejected[REJECT_COUNTRY] == len(no_east)


def test_fallback_keeps_the_budget() -> None:
    offers = [_offer(1, 0.4, "Texas, US"), _offer(2, 1.5, "California, US")]
    p = Placement.from_spec(
        {
            "placement": {
                "region": "us-east",
                "fallbackRegions": ["us-west", "us-central"],
                "maxHourlyCostUSD": 0.9,
            }
        }
    )
    outcome = place_with_fallback(offers, p)
    assert outcome.region_in_use == "us-central"
    assert [a.raw.id for a in outcome.accepted] == [1]


def test_fallback_drops_primary_preferences() -> None:
    p = Placement.from_spec(
        {
            "placement": {
                "region": "us-east",
                "preferredSubdivisions": ["NJ"],
                "fallbackRegions": ["us"],
            }
        }
    )
    assert p.for_region("us").preferred_subdivisions == frozenset()
    assert p.for_region("us").max_hourly_cost == p.max_hourly_cost


def test_no_fallback_means_controlled_refusal() -> None:
    p = Placement.from_spec({"placement": {"region": "us-east"}})
    outcome = place_with_fallback([_offer(1, 0.3, "Czechia, CZ")], p)
    assert outcome.accepted == [] and not outcome.fell_back
    assert outcome.region_in_use == "us-east"


def test_every_fallback_empty_reports_primary() -> None:
    p = Placement.from_spec({"placement": {"region": "us-east", "fallbackRegions": ["us-west"]}})
    outcome = place_with_fallback([_offer(1, 0.3, "Czechia, CZ")], p)
    assert outcome.accepted == [] and outcome.region_in_use == "us-east"


def test_search_asks_for_every_fallback_country() -> None:
    p = Placement.from_spec(
        {"placement": {"region": "us-east", "fallbackRegions": ["ca-east", "eu"]}}
    )
    countries = p.search_countries()
    assert "US" in countries and "CA" in countries and "DE" in countries
    assert Placement.from_spec({}).search_countries() == ()


# ---------- order handler: status shape ----------


class _Search:
    def __init__(self, offers: list[Offer]) -> None:
        self.offers = offers
        self.calls: list[OfferFilters] = []

    async def search_offers(self, filters: OfferFilters) -> list[Offer]:
        self.calls.append(filters)
        allowed = set(filters.countries)
        return [
            o for o in self.offers if not allowed or parse_location(o.geolocation)[0] in allowed
        ]


async def _order_status(
    monkeypatch: pytest.MonkeyPatch, spec: dict[str, Any], offers: list[Offer] | None = None
) -> tuple[dict[str, Any], _Search]:
    from vastai_operator.handlers import order

    search = _Search(offers if offers is not None else _offers())
    monkeypatch.setattr(order, "_client_for", lambda spec, ns: search)
    patch = _Patch()
    await order.on_create(spec=spec, patch=patch, namespace="default", logger=log)
    return patch.status, search


async def test_order_publishes_placement_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    status, search = await _order_status(
        monkeypatch,
        {
            "gpu": {"names": ["RTX_5090"]},
            "placement": {
                "region": "us-east",
                "preferredSubdivisions": ["NJ", "MD"],
                "spreadBy": ["hostId"],
            },
            "maxResults": 50,
        },
    )
    assert search.calls[0].countries == ("US",), "countries stay the server-side filter"
    assert status["phase"] == "Ready"
    assert status["region"] == "us-east" and status["regionInUse"] == "us-east"
    assert status["fellBackToRegion"] is False
    first = status["matchingOffers"][0]
    assert first["preferred"] is True and first["subdivision"] in {"NJ", "MD"}
    assert {"country", "subdivision", "machineId", "hostId"} <= set(first)
    assert status["cheapestOfferId"] == first["id"], "the pick is the best-ranked offer"
    searched = len(await search.search_offers(search.calls[0]))
    assert sum(status["rejectedOffers"].values()) + status["matchCount"] == searched


async def test_order_fallback_region_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    offers = [_offer(1, 0.3, "Texas, US"), _offer(2, 0.2, "Czechia, CZ")]
    status, search = await _order_status(
        monkeypatch,
        {
            "placement": {"region": "us-east", "fallbackRegions": ["us-central"]},
        },
        offers,
    )
    assert status["phase"] == "Ready"
    assert status["regionInUse"] == "us-central" and status["fellBackToRegion"] is True
    assert [o["id"] for o in status["matchingOffers"]] == [1]
    assert search.calls[0].countries == ("US",)


async def test_order_everything_rejected_is_nomatch(monkeypatch: pytest.MonkeyPatch) -> None:
    status, _ = await _order_status(
        monkeypatch,
        {
            "placement": {"allowedCountries": ["US"], "maxHourlyCostUSD": 0.01},
        },
    )
    assert status["phase"] == "NoMatch"
    assert status["cheapestOfferId"] is None
    assert status["rejectedOffers"][REJECT_PRICE] > 0


async def test_order_unavailable_inventory_is_nomatch(monkeypatch: pytest.MonkeyPatch) -> None:
    status, _ = await _order_status(monkeypatch, {"placement": {"region": "eu"}}, [])
    assert status["phase"] == "NoMatch" and status["rejectedOffers"] == {}


async def test_order_invalid_region_fails_permanently(monkeypatch: pytest.MonkeyPatch) -> None:
    from vastai_operator.handlers import order

    patch = _Patch()
    with pytest.raises(kopf.PermanentError):
        await order.on_create(
            spec={"placement": {"region": "mars"}}, patch=patch, namespace="default", logger=log
        )
    assert patch.status["phase"] == "Failed"


async def test_order_location_and_region_countries_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    _, search = await _order_status(
        monkeypatch,
        {
            "location": {"countries": ["DE"]},
            "placement": {"region": "us-west", "fallbackRegions": ["ca-west"]},
        },
    )
    assert search.calls[0].countries == ("CA", "DE", "US")


async def test_order_without_placement_keeps_old_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    status, search = await _order_status(monkeypatch, {"location": {"countries": ["US"]}})
    assert search.calls[0].countries == ("US",)
    prices = [o["pricePerHour"] for o in status["matchingOffers"]]
    assert prices == sorted(prices)
    assert status["region"] is None and status["fellBackToRegion"] is False


# ---------- group: host spread ----------


def _pool_order(entries: list[dict[str, Any]], spread: list[str] | None = None) -> dict[str, Any]:
    return {
        "metadata": {"name": "ord", "generation": 1},
        "spec": {"placement": {"spreadBy": spread}} if spread else {},
        "status": {"matchingOffers": entries, "rentalTypeInUse": "on-demand"},
    }


def _entry(oid: int, host: int, machine: int, price: float) -> dict[str, Any]:
    return {"id": oid, "hostId": host, "machineId": machine, "pricePerHour": price}


async def _reconcile(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCustom,
    replicas: int,
    group_spec: dict[str, Any] | None = None,
) -> _Patch:
    from vastai_operator.handlers import group

    monkeypatch.setattr(group, "_custom", lambda: fake)
    spec = _group_cr("grp", replicas)["spec"] | (group_spec or {})
    patch = _Patch()
    await group.reconcile(
        spec=spec, patch=patch, namespace="default", name="grp", uid="uid-123", logger=log
    )
    return patch


async def test_same_host_offers_are_not_both_used(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCustom()
    fake.add(
        "vastorders",
        _pool_order(
            [_entry(1, 10, 100, 0.1), _entry(2, 10, 101, 0.2), _entry(3, 11, 102, 0.3)],
            spread=["hostId"],
        ),
    )
    patch = await _reconcile(monkeypatch, fake, replicas=2)
    offers = sorted(c["spec"]["orderRef"]["offerId"] for c in _children(fake).values())
    assert offers == [1, 3], "offer 2 shares host 10 with offer 1"
    assert patch.status["phase"] == "Scaling"


async def test_same_host_without_spread_uses_cheapest(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCustom()
    fake.add(
        "vastorders",
        _pool_order(
            [_entry(1, 10, 100, 0.1), _entry(2, 10, 101, 0.2), _entry(3, 11, 102, 0.3)],
        ),
    )
    await _reconcile(monkeypatch, fake, replicas=2)
    offers = sorted(c["spec"]["orderRef"]["offerId"] for c in _children(fake).values())
    assert offers == [1, 2]


async def test_one_host_is_degraded_not_doubled(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCustom()
    fake.add(
        "vastorders",
        _pool_order(
            [_entry(1, 10, 100, 0.1), _entry(2, 10, 101, 0.2)],
            spread=["hostId"],
        ),
    )
    patch = await _reconcile(monkeypatch, fake, replicas=2)
    assert len(_children(fake)) == 1
    assert patch.status["phase"] == "Degraded"
    assert "1 placeable offers for 2 replicas" in patch.status["message"]


async def test_launched_child_blocks_its_rented_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host a running child rents counts even after its offer left the pool."""
    fake = FakeCustom()
    fake.add(
        "vastorders",
        _pool_order(
            [_entry(2, 10, 101, 0.2), _entry(3, 11, 102, 0.3)],
            spread=["hostId"],
        ),
    )
    running = _child("grp-0", "grp", 1, instance_id=555, phase="Running")
    running["status"].update({"hostId": 10, "machineId": 100})
    fake.add("vastinstances", running)
    await _reconcile(monkeypatch, fake, replicas=2)
    assert _children(fake)["grp-1"]["spec"]["orderRef"]["offerId"] == 3


async def test_rollover_replacement_host_also_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCustom()
    fake.add(
        "vastorders",
        _pool_order(
            [_entry(2, 10, 101, 0.2), _entry(3, 12, 103, 0.3), _entry(4, 13, 104, 0.4)],
            spread=["hostId"],
        ),
    )
    child = _child("grp-0", "grp", 9, instance_id=555, phase="Running")
    child["status"].update({"hostId": 11, "rolloverInstanceId": 556, "rolloverHostId": 12})
    fake.add("vastinstances", child)
    await _reconcile(monkeypatch, fake, replicas=2)
    assert _children(fake)["grp-1"]["spec"]["orderRef"]["offerId"] == 2


async def test_spread_by_machine_allows_same_host(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCustom()
    fake.add(
        "vastorders",
        _pool_order(
            [_entry(1, 10, 100, 0.1), _entry(2, 10, 101, 0.2), _entry(3, 10, 100, 0.3)],
            spread=["machineId"],
        ),
    )
    await _reconcile(monkeypatch, fake, replicas=2)
    offers = sorted(c["spec"]["orderRef"]["offerId"] for c in _children(fake).values())
    assert offers == [1, 2]


async def test_children_get_the_group_surge_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCustom()
    fake.add("vastorders", _pool_order([_entry(1, 10, 100, 0.1), _entry(2, 11, 101, 0.2)]))
    await _reconcile(monkeypatch, fake, replicas=2, group_spec={"maxSurge": 2})
    for child in _children(fake).values():
        assert child["spec"]["surge"] == {"group": "grp", "maxSurge": 2, "spreadBy": []}


async def test_existing_children_get_updated_surge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Children from before maxSurge/spreadBy existed are brought up to date."""
    fake = FakeCustom()
    fake.add("vastorders", _pool_order([_entry(1, 10, 100, 0.1)], spread=["hostId"]))
    old = _child("grp-0", "grp", 1, instance_id=5, phase="Running")
    fake.add("vastinstances", old)
    await _reconcile(monkeypatch, fake, replicas=1, group_spec={"maxSurge": 1})
    assert old["spec"]["surge"] == {"group": "grp", "maxSurge": 1, "spreadBy": ["hostId"]}


async def test_launched_children_count_as_placeable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rented offers leave the search; the group is Scaling, not Degraded."""
    fake = FakeCustom()
    fake.add("vastorders", _pool_order([_entry(3, 12, 102, 0.3)], spread=["hostId"]))
    for i, host in enumerate((10, 11)):
        child = _child(f"grp-{i}", "grp", i + 1, instance_id=50 + i, phase="Running")
        child["status"]["hostId"] = host
        fake.add("vastinstances", child)
    patch = await _reconcile(monkeypatch, fake, replicas=3)
    assert patch.status["phase"] == "Scaling"
    assert _children(fake)["grp-2"]["spec"]["orderRef"]["offerId"] == 3


async def test_fixture_pool_spread_by_host(monkeypatch: pytest.MonkeyPatch) -> None:
    status, _ = await _order_status(
        monkeypatch,
        {
            "placement": {"spreadBy": ["hostId"]},
            "maxResults": 60,
        },
    )
    fake = FakeCustom()
    order = _pool_order(status["matchingOffers"], spread=["hostId"])
    fake.add("vastorders", order)
    distinct_hosts = len({o["hostId"] for o in status["matchingOffers"]})
    patch = await _reconcile(monkeypatch, fake, replicas=distinct_hosts + 3)
    hosts = [
        next(
            o["hostId"]
            for o in status["matchingOffers"]
            if o["id"] == c["spec"]["orderRef"]["offerId"]
        )
        for c in _children(fake).values()
    ]
    assert len(hosts) == len(set(hosts)) == distinct_hosts
    assert patch.status["phase"] == "Degraded"


# ---------- maxSurge gate ----------


@pytest.fixture(autouse=True)
def _reset_surge() -> None:
    surge.reset()


def _sibling(name: str, rolling: bool) -> dict[str, Any]:
    return {"metadata": {"name": name}, "status": {"rolloverInstanceId": 9 if rolling else None}}


SURGE_SPEC = {"surge": {"group": "grp", "maxSurge": 1}}


def test_surge_outside_a_group_is_free() -> None:
    assert surge.acquire({}, "ns", "x", list_siblings=lambda *_: [])[0]


def test_surge_slot_taken_by_a_rolling_sibling() -> None:
    granted, why = surge.acquire(
        SURGE_SPEC, "ns", "grp-1", list_siblings=lambda *_: [_sibling("grp-0", True)]
    )
    assert not granted and "1/1" in why


def test_surge_claim_covers_the_unwritten_status() -> None:
    siblings = lambda *_: [_sibling("grp-0", False), _sibling("grp-1", False)]  # noqa: E731
    assert surge.acquire(SURGE_SPEC, "ns", "grp-0", list_siblings=siblings)[0]
    # grp-0's rolloverInstanceId is not in k8s yet; its claim still counts.
    assert not surge.acquire(SURGE_SPEC, "ns", "grp-1", list_siblings=siblings)[0]


def test_surge_claim_expires() -> None:
    clock = [1000.0]
    siblings = lambda *_: [_sibling("grp-0", False)]  # noqa: E731
    assert surge.acquire(SURGE_SPEC, "ns", "grp-0", now=lambda: clock[0], list_siblings=siblings)[0]
    clock[0] += surge.CLAIM_TTL_SECONDS + 1
    assert surge.acquire(SURGE_SPEC, "ns", "grp-1", now=lambda: clock[0], list_siblings=siblings)[0]


def test_surge_release_frees_the_slot() -> None:
    siblings = lambda *_: []  # noqa: E731
    assert surge.acquire(SURGE_SPEC, "ns", "grp-0", list_siblings=siblings)[0]
    surge.release(SURGE_SPEC, "ns", "grp-0")
    assert surge.acquire(SURGE_SPEC, "ns", "grp-1", list_siblings=siblings)[0]


def test_surge_two_slots() -> None:
    spec = {"surge": {"group": "grp", "maxSurge": 2}}
    siblings = lambda *_: [_sibling("grp-0", True)]  # noqa: E731
    assert surge.acquire(spec, "ns", "grp-1", list_siblings=siblings)[0]
    assert not surge.acquire(spec, "ns", "grp-2", list_siblings=siblings)[0]


def test_surge_own_rollover_does_not_block_itself() -> None:
    assert surge.acquire(
        SURGE_SPEC, "ns", "grp-0", list_siblings=lambda *_: [_sibling("grp-0", True)]
    )[0]


def test_surge_groups_are_independent() -> None:
    siblings = lambda *_: []  # noqa: E731
    assert surge.acquire(SURGE_SPEC, "ns", "grp-0", list_siblings=siblings)[0]
    other = {"surge": {"group": "other", "maxSurge": 1}}
    assert surge.acquire(other, "ns", "other-0", list_siblings=siblings)[0]


def test_spread_key_skips_missing_values() -> None:
    assert spread_key({"hostId": 1, "machineId": None}, ("hostId", "machineId")) == (("hostId", 1),)

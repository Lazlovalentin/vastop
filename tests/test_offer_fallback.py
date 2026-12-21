"""Offer selection for launches: refused offers, offers already rented, failed hosts.

Also covers how an in-flight replacement's reason is recovered when an older
CRD schema pruned ``status.rolloverReason``.
"""

from __future__ import annotations

from typing import Any, ClassVar

import kopf
import pytest
from kubernetes.client import ApiException

from tests.fake_k8s import OpenJournal
from vastai_operator import launcher, resolver
from vastai_operator.handlers.instance import (
    REASON_BLUE_GREEN,
    REASON_EXPIRY,
    _rented_offers,
    _rollover_reason,
)
from vastai_operator.resolver import TemplateSpec
from vastai_operator.vast_client import VastAPIError

SPEC: dict[str, Any] = {"templateRef": {"name": "t"}, "orderRef": {"name": "o"}}


class _Custom:
    def __init__(self, order: dict[str, Any]) -> None:
        self.order = order

    def get_namespaced_custom_object(self, group, version, namespace, plural, name):  # type: ignore[no-untyped-def]
        if plural != "vastorders" or name != self.order["metadata"]["name"]:
            raise ApiException(status=404)
        return self.order


def _order(prices: dict[int, float], **status: Any) -> dict[str, Any]:
    offers = [{"id": oid, "pricePerHour": p} for oid, p in prices.items()]
    cheapest = min(prices, key=prices.__getitem__) if prices else None
    return {
        "metadata": {"name": "o", "generation": 4},
        "status": {
            "matchingOffers": offers,
            "cheapestOfferId": cheapest,
            "cheapestPricePerHour": prices.get(cheapest) if cheapest else None,
            **status,
        },
    }


@pytest.fixture
def order(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    def _install(prices: dict[int, float], **status: Any) -> None:
        monkeypatch.setattr(resolver, "_custom", lambda: _Custom(_order(prices, **status)))

    return _install


# ---------- resolver.fetch_order_candidates ----------


def test_candidates_keep_the_orders_ranking(order) -> None:  # type: ignore[no-untyped-def]
    """The Order publishes best-first (preferred subdivision, then price);
    re-sorting by price here would throw the placement preference away."""
    order({12: 0.5, 10: 0.3, 11: 0.4})
    assert [c.offer_id for c in resolver.fetch_order_candidates("ns", "o")] == [12, 10, 11]


def test_avoided_offers_go_last_keeping_rank(order) -> None:  # type: ignore[no-untyped-def]
    order({12: 0.5, 10: 0.3, 11: 0.4})
    picks = resolver.fetch_order_candidates("ns", "o", avoid={12})
    assert [c.offer_id for c in picks] == [10, 11, 12]


def test_candidates_drop_excluded_offers(order) -> None:  # type: ignore[no-untyped-def]
    order({10: 0.3, 11: 0.4})
    picks = resolver.fetch_order_candidates("ns", "o", exclude={10})
    assert [c.offer_id for c in picks] == [11]
    assert picks[0].resolved_marker == "o@4#11"


def test_candidates_move_avoided_offers_last(order) -> None:  # type: ignore[no-untyped-def]
    order({10: 0.3, 11: 0.4, 12: 0.5})
    picks = resolver.fetch_order_candidates("ns", "o", avoid={10})
    assert [c.offer_id for c in picks] == [11, 12, 10]


def test_avoided_offer_is_still_used_when_it_is_the_only_one(order) -> None:  # type: ignore[no-untyped-def]
    order({10: 0.3})
    assert [c.offer_id for c in resolver.fetch_order_candidates("ns", "o", avoid={10})] == [10]


def test_all_offers_excluded_is_temporary(order) -> None:  # type: ignore[no-untyped-def]
    order({10: 0.3})
    with pytest.raises(kopf.TemporaryError, match="no usable"):
        resolver.fetch_order_candidates("ns", "o", exclude={10})


def test_empty_order_is_temporary(order) -> None:  # type: ignore[no-untyped-def]
    order({})
    with pytest.raises(kopf.TemporaryError):
        resolver.fetch_order_candidates("ns", "o")


def test_legacy_status_with_only_cheapest(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = {
        "metadata": {"name": "o", "generation": 1},
        "status": {"cheapestOfferId": 7, "cheapestPricePerHour": 0.2},
    }
    monkeypatch.setattr(resolver, "_custom", lambda: _Custom(legacy))
    assert [c.offer_id for c in resolver.fetch_order_candidates("ns", "o")] == [7]


def test_pinned_offer_ignores_exclude_list_semantics(order) -> None:  # type: ignore[no-untyped-def]
    order({10: 0.3, 11: 0.4})
    picks = resolver.fetch_order_candidates("ns", "o", offer_id=11)
    assert [c.offer_id for c in picks] == [11]


def test_bid_and_market_come_from_status(order) -> None:  # type: ignore[no-untyped-def]
    order({10: 0.3}, rentalTypeInUse="interruptible", effectiveBidPerHour=0.25)
    pick = resolver.fetch_order_candidates("ns", "o")[0]
    assert pick.rental_type == "interruptible"
    assert pick.bid_price_per_hour == pytest.approx(0.25)


def test_missing_order_is_temporary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        resolver, "_custom", lambda: _Custom(_order({1: 0.1}) | {"metadata": {"name": "x"}})
    )
    with pytest.raises(kopf.TemporaryError, match="not found"):
        resolver.fetch_order_candidates("ns", "o")


# ---------- launcher.launch_instance ----------


class _Client:
    """Answers create_instance from a script of outcomes, one per call."""

    script: ClassVar[list[Any]] = []
    calls: ClassVar[list[int]] = []

    def __init__(self, api_key: str, owner_uid: str | None = None) -> None:
        pass

    async def create_instance(self, *, offer_id: int, **_: Any) -> int:
        type(self).calls.append(offer_id)
        outcome = type(self).script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return int(outcome)


@pytest.fixture
def launch_env(monkeypatch: pytest.MonkeyPatch, order):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        launcher,
        "fetch_template",
        lambda ns, name: TemplateSpec(
            name="t", generation=2, image="img:v1", disk_gb=10, env={}, onstart=None, ssh_key=None
        ),
    )
    monkeypatch.setattr(launcher, "resolve_api_key", lambda spec, ns: "k")
    monkeypatch.setattr(launcher, "VastClient", _Client)
    _Client.calls = []
    order({10: 0.3, 11: 0.4, 12: 0.5, 13: 0.6})

    def _script(*outcomes: Any) -> type[_Client]:
        _Client.script = list(outcomes)
        return _Client

    return _script


async def test_refused_offer_falls_through_to_next(launch_env) -> None:  # type: ignore[no-untyped-def]
    client = launch_env(VastAPIError("400 no_such_ask", status_code=400), 555)
    result = await launcher.launch_instance(SPEC, "ns", journal=OpenJournal())
    assert client.calls == [10, 11]
    assert result.instance_id == 555
    assert result.offer_id == 11
    assert result.order.resolved_marker == "o@4#11"


async def test_server_error_stops_without_trying_another_offer(launch_env) -> None:  # type: ignore[no-untyped-def]
    client = launch_env(VastAPIError("503 upstream", status_code=503), 555)
    with pytest.raises(launcher.LaunchError, match="503"):
        await launcher.launch_instance(SPEC, "ns", journal=OpenJournal())
    assert client.calls == [10], "an ambiguous failure must not rent a second offer"


async def test_unknown_status_stops(launch_env) -> None:  # type: ignore[no-untyped-def]
    client = launch_env(VastAPIError("read timed out"), 555)
    with pytest.raises(launcher.LaunchError):
        await launcher.launch_instance(SPEC, "ns", journal=OpenJournal())
    assert client.calls == [10]


async def test_attempts_are_bounded(launch_env) -> None:  # type: ignore[no-untyped-def]
    refusal = VastAPIError("400", status_code=400)
    client = launch_env(refusal, refusal, refusal, 555)
    with pytest.raises(launcher.LaunchError, match=r"offer 10.*offer 11.*offer 12"):
        await launcher.launch_instance(SPEC, "ns", journal=OpenJournal())
    assert client.calls == [10, 11, 12]


async def test_excluded_offer_is_never_asked_for(launch_env) -> None:  # type: ignore[no-untyped-def]
    client = launch_env(777)
    result = await launcher.launch_instance(SPEC, "ns", journal=OpenJournal(), exclude_offers={10, 11})
    assert client.calls == [12]
    assert result.offer_id == 12


async def test_avoided_offer_is_asked_for_last(launch_env) -> None:  # type: ignore[no-untyped-def]
    client = launch_env(777)
    await launcher.launch_instance(SPEC, "ns", journal=OpenJournal(), avoid_offers={10})
    assert client.calls == [11]


# ---------- VastAPIError ----------


@pytest.mark.parametrize(
    ("code", "rejected"),
    [(400, True), (404, True), (429, True), (499, True), (500, False), (503, False), (None, False)],
)
def test_rejected_means_4xx_only(code: int | None, rejected: bool) -> None:
    assert VastAPIError("x", status_code=code).rejected is rejected


def test_error_message_is_still_redacted() -> None:
    err = VastAPIError("GET https://x/?api_key=SECRET failed", status_code=400)
    assert "SECRET" not in str(err)


# ---------- handler helpers ----------


def test_rented_offers_collects_serving_and_replacement() -> None:
    assert _rented_offers({"offerId": 10, "rolloverOfferId": "11"}) == {10, 11}
    assert _rented_offers({"offerId": None}) == set()


BG = {"updateStrategy": {"type": "BlueGreen"}}


@pytest.mark.parametrize(
    ("spec", "status", "expected"),
    [
        ({}, {"rolloverReason": "BlueGreen"}, REASON_BLUE_GREEN),
        (BG, {"rolloverReason": "Expiry"}, REASON_EXPIRY),
        # Pruned by a pre-0.4 schema: recover it from what green was built from.
        (BG, {"rolloverResolvedTemplate": "t@2", "resolvedTemplate": "t@1"}, REASON_BLUE_GREEN),
        (
            BG,
            {
                "rolloverResolvedOrder": "o2@1#5",
                "resolvedOrder": "o@1#4",
                "rolloverResolvedTemplate": "t@1",
                "resolvedTemplate": "t@1",
            },
            REASON_BLUE_GREEN,
        ),
        # Same template and order, other offer: an expiry rollover.
        (
            BG,
            {
                "rolloverResolvedOrder": "o@1#5",
                "resolvedOrder": "o@1#4",
                "rolloverResolvedTemplate": "t@1",
                "resolvedTemplate": "t@1",
            },
            REASON_EXPIRY,
        ),
        # Recreate strategy never has a blue-green in flight.
        ({}, {"rolloverResolvedTemplate": "t@2", "resolvedTemplate": "t@1"}, REASON_EXPIRY),
        (BG, {}, REASON_EXPIRY),
    ],
)
def test_rollover_reason(spec: dict[str, Any], status: dict[str, Any], expected: str) -> None:
    assert _rollover_reason(spec, status) == expected


# ---------- pinned group children and sibling hosts (O03) ----------


def _install_entries(monkeypatch: pytest.MonkeyPatch, entries: list[dict[str, Any]]) -> None:
    obj = {
        "metadata": {"generation": 1},
        "status": {"matchingOffers": entries, "rentalTypeInUse": "on-demand"},
    }
    monkeypatch.setattr(resolver, "_read_order", lambda ns, name: obj)


def test_pin_that_is_already_rented_opens_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_entries(monkeypatch, [{"id": 1, "pricePerHour": 0.1}, {"id": 2, "pricePerHour": 0.2}])
    picks = resolver.fetch_order_candidates("ns", "o", offer_id=1, exclude={1})
    assert [p.offer_id for p in picks] == [2]


def test_pin_still_wins_when_not_rented(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_entries(monkeypatch, [{"id": 1, "pricePerHour": 0.1}, {"id": 2, "pricePerHour": 0.2}])
    assert [p.offer_id for p in resolver.fetch_order_candidates("ns", "o", offer_id=2)] == [2]


def test_sibling_hosts_are_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_entries(
        monkeypatch,
        [
            {"id": 1, "pricePerHour": 0.1, "hostId": 7, "machineId": 70},
            {"id": 2, "pricePerHour": 0.2, "hostId": 8, "machineId": 80},
            {"id": 3, "pricePerHour": 0.3, "hostId": 9, "machineId": 70},
            {"id": 4, "pricePerHour": 0.4},
        ],
    )
    picks = resolver.fetch_order_candidates(
        "ns", "o", exclude_hosts={("hostId", 7), ("machineId", 70)}
    )
    assert [p.offer_id for p in picks] == [2, 4]
    assert picks[0].host_id == 8 and picks[0].machine_id == 80
    assert picks[1].host_id is None


def test_pinned_offer_on_sibling_host_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    import kopf

    _install_entries(monkeypatch, [{"id": 1, "pricePerHour": 0.1, "hostId": 7}])
    with pytest.raises(kopf.TemporaryError):
        resolver.fetch_order_candidates("ns", "o", offer_id=1, exclude_hosts={("hostId", 7)})


def test_sibling_occupancy_reads_pins_rentals_and_replacements() -> None:
    from vastai_operator import surge

    siblings = [
        {
            "metadata": {"name": "g-0"},
            "spec": {"orderRef": {"offerId": 1}},
            "status": {
                "offerId": 5,
                "hostId": 7,
                "machineId": 70,
                "rolloverOfferId": 6,
                "rolloverHostId": 8,
            },
        },
        {
            "metadata": {"name": "g-1"},
            "spec": {"orderRef": {"offerId": 2}},
            "status": {"offerId": 2, "hostId": 9},
        },
    ]
    spec = {"surge": {"group": "g", "maxSurge": 1, "spreadBy": ["hostId", "machineId"]}}
    offers, hosts = surge.sibling_occupancy(spec, "ns", "g-1", list_siblings=lambda *_: siblings)
    assert offers == {1, 5, 6}
    assert hosts == {("hostId", 7), ("machineId", 70), ("hostId", 8)}
    # Without spreadBy only offers are kept apart; hosts may be shared.
    no_spread = {"surge": {"group": "g", "maxSurge": 1}}
    offers, hosts = surge.sibling_occupancy(no_spread, "ns", "g-1", list_siblings=lambda *_: siblings)
    assert offers == {1, 5, 6} and hosts == set()
    assert surge.sibling_occupancy({}, "ns", "x") == (set(), set())

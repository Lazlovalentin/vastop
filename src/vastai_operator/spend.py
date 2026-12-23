"""Ceilings on the hourly cost of an account and of a VastInstanceGroup.

Checked before every paid create, and before a rental is destroyed to replace
it. A ceiling only refuses launches: it never destroys a rental.

What is spent comes from the account inventory, so rentals the operator does
not manage count too, a stopped one at its full price because it can resume.
The inventory does not show a create that is still on its way. An in-process
claim covers that gap: it is taken in the same step as the check, without an
await in between, so two launches cannot pass on the same room. An operator
that takes over has no claims: it counts the launches recorded in
``status.operation``. Neither is kept per account, because two API keys can
belong to one: with several accounts a launch may wait for another one's.

A replacement that destroys first does not count the rental it gives up, and it
is always allowed when it costs no more than that one.
"""

from __future__ import annotations

import datetime as dt
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import kopf

from . import surge
from .config import CONFIG
from .labels import owner_uid
from .operations import SERVING, Journal, RecordedLaunch, recorded_launches
from .vast_client import SEARCH_DISK_GB

if TYPE_CHECKING:
    from .resolver import OrderPick
    from .vast_client import VastClient

# A running rental reports a slightly other price than its offer.
TOLERANCE = 0.02
# From the check before a destroy until the create that follows.
RESERVED_SECONDS = 120.0
# How long the listing may lag behind a create that was answered.
CONFIRMED_SECONDS = 60.0
HOURS_PER_MONTH = 720  # how Vast.ai turns the storage price into an hourly one


class LaunchHeld(kopf.TemporaryError):
    """Not launched, and nothing was destroyed for it."""


class SpendLimitReached(LaunchHeld):
    """No offer fits below the ceiling. Vast.ai was not asked."""


@dataclass(frozen=True)
class _Claim:
    group: tuple[str, str] | None
    cost: float
    expires: float
    # The rental this launch destroys first, and what that one cost.
    replaces: int | None = None
    freed: float = 0.0
    # Set when the create is sent; the old rental is destroyed by then.
    label: str | None = None


# One per VastInstance UID: the launches of one object run one at a time.
_claims: dict[str, _Claim] = {}


def reset() -> None:
    """Tests only."""
    _claims.clear()


def _price(value: Any) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price >= 0 else None


def committed_cost(instances: Iterable[dict[str, Any]]) -> float:
    """USD per hour of raw inventory rows if all of them run.

    Unlike ``cost.hourly_cost``, a stopped rental counts in full: it can resume.
    A row without a price counts as 0.
    """
    return sum(_price(row.get("dph_total")) or 0.0 for row in instances)


def offer_price(pick: OrderPick, disk_gb: float) -> float | None:
    """USD per hour of this offer with this disk. None = unknown.

    A bid is for the machine alone; the price of an offer has a small disk in it.
    """
    bid = pick.rental_type == "interruptible"
    price = _price(pick.bid_price_per_hour if bid else pick.price_per_hour)
    storage = _price(pick.storage_cost)
    if not price or storage is None:
        return None
    extra_gb = disk_gb if bid else max(0.0, disk_gb - SEARCH_DISK_GB)
    return price + storage * extra_gb / HOURS_PER_MONTH


def _usd(value: float) -> str:
    return f"${value:.3f}/h"


@dataclass(frozen=True)
class _Limit:
    amount: float
    what: str
    # None = the whole account.
    group: tuple[str, str] | None = None
    uids: frozenset[str] = frozenset()
    ids: frozenset[int] = frozenset()

    def covers(self, row: dict[str, Any]) -> bool:
        if self.group is None:
            return True
        return owner_uid(row.get("label")) in self.uids or int(row["id"]) in self.ids


@dataclass
class Budget:
    """The ceilings that apply to one launch, on one listing of the account."""

    uid: str
    limits: tuple[_Limit, ...] = ()
    rows: list[dict[str, Any]] = field(default_factory=list)
    recorded: list[RecordedLaunch] = field(default_factory=list)
    group: tuple[str, str] | None = None
    replaces: int | None = None
    freed: float = 0.0
    # The cheapest offer that did not fit.
    refusal: SpendLimitReached | None = None
    _refused_price: float = math.inf

    def fits(self, pick: OrderPick, disk_gb: float) -> bool:
        price = offer_price(pick, disk_gb)
        reason = self._why_not(price)
        if reason is None:
            return True
        cost = math.inf if price is None else price
        if self.refusal is None or cost < self._refused_price:
            self._refused_price = cost
            shown = "without a price" if price is None else f"at {_usd(price)}"
            self.refusal = SpendLimitReached(
                f"offer {pick.offer_id} {shown} not rented: {reason}", delay=60
            )
        return False

    def reserve(self, picks: list[OrderPick], disk_gb: float) -> None:
        """Hold room for the most expensive of ``picks`` until the launch."""
        self._claim(max(offer_price(p, disk_gb) or 0.0 for p in picks))

    def claim(self, pick: OrderPick, disk_gb: float) -> bool:
        """Check and claim in one step. False = too expensive, try another."""
        if not self.limits:
            return True
        if not self.fits(pick, disk_gb):
            return False
        held = _claims.get(self.uid)
        reserved = held.cost if held and held.label is None else 0.0
        self._claim(max(reserved, offer_price(pick, disk_gb) or 0.0))
        return True

    def sending(self, label: str) -> None:
        self._update(label=label, expires=time.monotonic() + CONFIG.create_settle_seconds)

    def confirmed(self) -> None:
        self._update(expires=time.monotonic() + CONFIRMED_SECONDS)

    def not_rented(self) -> None:
        """A launch that already gave up its old rental keeps the room for a retry."""
        if self.replaces is None:
            _claims.pop(self.uid, None)
        else:
            self._update(label=None, expires=time.monotonic() + RESERVED_SECONDS)

    def _claim(self, cost: float) -> None:
        _claims[self.uid] = _Claim(
            self.group, cost, time.monotonic() + RESERVED_SECONDS,
            self.replaces, self.freed,
        )

    def _update(self, **changes: Any) -> None:
        if self.uid in _claims:
            _claims[self.uid] = replace(_claims[self.uid], **changes)

    def _why_not(self, price: float | None) -> str | None:
        for limit in self.limits:
            if price is None:
                return f"{limit.what} is limited to {_usd(limit.amount)}"
            if price <= self.freed:
                continue
            spent = self._spent(limit)
            if isinstance(spent, str):
                return spent
            if spent + price > limit.amount * (1 + TOLERANCE):
                return f"{limit.what} costs {_usd(spent)} of at most {_usd(limit.amount)}"
        return None

    def _spent(self, limit: _Limit) -> float | str:
        """What counts against ``limit`` now, or why that cannot be told."""
        now = time.monotonic()
        claims = [
            c for uid, c in _claims.items()
            if uid != self.uid and c.expires > now
            and limit.group in (None, c.group)
        ]
        given_up = {self.replaces} | {c.replaces for c in claims if c.label}
        rows = {
            int(r["id"]): r for r in self.rows
            if limit.covers(r) and int(r["id"]) not in given_up
        }
        unpriced = sorted(i for i, r in rows.items() if _price(r.get("dph_total")) is None)
        if unpriced:
            return f"{limit.what} is limited, but instances {unpriced} have no price"
        listed = {r.get("label") for r in self.rows}
        coming = 0.0
        for c in claims:
            if c.label is None or c.label not in listed:
                old = rows.get(c.replaces) if c.replaces is not None else None
                coming += max(0.0, c.cost - committed_cost([old] if old else []))
        claimed = {c.label for c in _claims.values()}
        for launch in self.recorded:
            if (launch.uid == self.uid or launch.label in listed | claimed
                    or (limit.group is not None and launch.uid not in limit.uids)):
                continue
            cost = _price(launch.cost)
            if cost is None:
                return f"{limit.what} is limited, but launch {launch.label} has no price"
            coming += cost
        return committed_cost(rows.values()) + coming


async def open_budget(client: VastClient, spec: dict[str, Any], journal: Journal) -> Budget:
    """The ceilings for this launch. An inventory that cannot be read raises."""
    ref = journal.ref
    cfg = surge.SurgeConfig.from_spec(spec)
    group = (ref.namespace, cfg.group) if cfg else None
    limits = []
    if CONFIG.max_hourly_cost_usd is not None:
        limits.append(_Limit(CONFIG.max_hourly_cost_usd, "the Vast.ai account"))
    if cfg and cfg.max_hourly_cost is not None:
        uids, ids = surge.members(ref.namespace, cfg.group)
        limits.append(_Limit(
            cfg.max_hourly_cost, f"VastInstanceGroup {cfg.group}", group,
            frozenset(uids | {ref.uid}), frozenset(ids),
        ))
    if not limits:
        return Budget(ref.uid)

    # Records first, then a fresh listing: a launch that is settled in between is
    # in both. The other way round it would be in neither.
    recorded = await recorded_launches()
    rows = await client.list_instances()
    replaces, freed = None, 0.0
    if journal.slot == SERVING:
        if journal.seen.get("instanceId"):
            replaces = int(journal.seen["instanceId"])
            freed = committed_cost(r for r in rows if int(r["id"]) == replaces)
        held = _claims.get(ref.uid)
        if held and held.expires > time.monotonic() and replaces in (None, held.replaces):
            # Already destroyed: the listing may no longer say what it cost.
            replaces, freed = held.replaces, max(freed, held.freed)
    return Budget(ref.uid, tuple(limits), rows, recorded, group, replaces, freed)


def refusal_status(exc: SpendLimitReached, at_stake: str = "") -> dict[str, str]:
    """``status.spendLimit`` of the VastInstance that was not launched."""
    return {
        "message": f"{at_stake}{exc}",
        "refusedAt": dt.datetime.now(dt.UTC).isoformat(),
    }

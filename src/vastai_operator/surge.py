"""maxSurge for VastInstanceGroup: how many children may hold a second rental.

A blue-green update or a pre-expiry rollover rents a replacement next to the
current machine. In a group every child would do that on the same sync tick
after a template change, doubling the bill and draining the offer pool at
once. The group injects ``spec.surge = {group, maxSurge}`` into each child;
before a child launches a replacement it asks :func:`acquire` for a slot.

Occupied slots are read from the siblings' ``status.rolloverInstanceId``.
That status is written by kopf only after the handler returns, so a launch
that just happened is not visible yet: an in-process claim covers that gap
until the child's next sync tick, which releases it, or at most for
``CLAIM_TTL_SECONDS``. The operator runs
one active replica (leadership.py), so in-process claims are enough; after a
failover a launch that was cut off is still visible as the sibling's
``status.operation`` and counts as an occupied slot.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from kubernetes import client as k8s_client

from .config import CONFIG

CLAIM_TTL_SECONDS = 120.0
LABEL = "vast.ai/group"

_claims: dict[tuple[str, str], dict[str, float]] = {}

# Status keys holding what a child rents, per spreadBy field: the serving
# rental and, during a rollover, its replacement.
RENTED_FIELDS: dict[str, tuple[str, str]] = {
    "hostId": ("hostId", "rolloverHostId"),
    "machineId": ("machineId", "rolloverMachineId"),
}


@dataclass(frozen=True)
class SurgeConfig:
    group: str
    max_surge: int
    spread_by: tuple[str, ...] = ()
    max_hourly_cost: float | None = None  # see spend.py

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> SurgeConfig | None:
        raw = spec.get("surge") or {}
        group = raw.get("group")
        if not group:
            return None
        ceiling = raw.get("maxHourlyCostUSD")
        return cls(
            group=str(group),
            max_surge=max(1, int(raw.get("maxSurge", 1))),
            spread_by=tuple(raw.get("spreadBy") or ()),
            max_hourly_cost=None if ceiling is None else float(ceiling),
        )


def _list_siblings(namespace: str, group: str) -> list[dict[str, Any]]:
    resp = k8s_client.CustomObjectsApi().list_namespaced_custom_object(
        group=CONFIG.api_group,
        version=CONFIG.api_version,
        namespace=namespace,
        plural="vastinstances",
        label_selector=f"{LABEL}={group}",
    )
    return list(cast(dict[str, Any], resp).get("items", []))


def members(namespace: str, group: str) -> tuple[set[str], set[int]]:
    """UIDs of the children and the rentals their status records."""
    children = _list_siblings(namespace, group)
    recorded = {
        int(status[key])
        for child in children
        if (status := child.get("status") or {})
        for key in ("instanceId", "rolloverInstanceId")
        if status.get(key)
    }
    return {str(child["metadata"].get("uid")) for child in children}, recorded


def acquire(
    spec: dict[str, Any],
    namespace: str,
    name: str,
    *,
    recreate: bool = False,
    now: Callable[[], float] = time.monotonic,
    list_siblings: Callable[[str, str], list[dict[str, Any]]] | None = None,
) -> tuple[bool, str]:
    """Take a surge slot for child ``name``. Returns (granted, reason).

    With ``recreate`` the child gives up its rental first, so siblings that do
    not serve right now count too.
    """
    cfg = SurgeConfig.from_spec(spec)
    if cfg is None or not name:
        return True, "not in a group"
    key = (namespace, cfg.group)
    t = now()
    claims = {c: ts for c, ts in _claims.get(key, {}).items() if t - ts < CLAIM_TTL_SECONDS}
    busy = set(claims)
    for sibling in (list_siblings or _list_siblings)(namespace, cfg.group):
        sname = sibling["metadata"]["name"]
        status = sibling.get("status") or {}
        renting = (status.get("operation") or {}).get("slot") == "replacement"
        if status.get("rolloverInstanceId") or renting or (recreate and not serving(status)):
            busy.add(sname)
    busy.discard(name)
    if len(busy) >= cfg.max_surge:
        _claims[key] = claims
        return False, f"waiting for a surge slot ({len(busy)}/{cfg.max_surge} in use)"
    claims[name] = t
    _claims[key] = claims
    return True, "slot granted"


def serving(status: dict[str, Any]) -> bool:
    """Whether a child has a running worker that is not known to be unhealthy."""
    return (
        bool(status.get("instanceId"))
        and status.get("phase") == "Running"
        and status.get("workerHealthy") is not False
    )


def launching(status: dict[str, Any], field: str) -> Any:
    """What a launch without a recorded outcome may be renting."""
    return ((status.get("operation") or {}).get("rental") or {}).get(field)


def _held_offers(child: dict[str, Any]) -> set[int]:
    pin = ((child.get("spec") or {}).get("orderRef") or {}).get("offerId")
    status = child.get("status") or {}
    held = (pin, status.get("offerId"), status.get("rolloverOfferId"), launching(status, "offerId"))
    return {int(v) for v in held if v is not None}


def _held_hosts(child: dict[str, Any], spread_by: tuple[str, ...]) -> set[tuple[str, int]]:
    status = child.get("status") or {}
    return {
        (field, int(value))
        for field in spread_by
        for value in (
            *(status.get(key) for key in RENTED_FIELDS.get(field, ())),
            launching(status, field),
        )
        if value is not None
    }


def sibling_occupancy(
    spec: dict[str, Any],
    namespace: str,
    name: str,
    list_siblings: Callable[[str, str], list[dict[str, Any]]] | None = None,
) -> tuple[set[int], set[tuple[str, int]]]:
    """Offers and machines/hosts the other children of this group hold.

    A replacement must not take a sibling's pinned offer, nor -- with the
    Order's ``spreadBy`` -- land on a machine or host a sibling rents (two
    replicas on one host share its failures)."""
    cfg = SurgeConfig.from_spec(spec)
    if cfg is None:
        return set(), set()
    offers: set[int] = set()
    hosts: set[tuple[str, int]] = set()
    for sibling in (list_siblings or _list_siblings)(namespace, cfg.group):
        if sibling["metadata"]["name"] == name:
            continue
        offers |= _held_offers(sibling)
        hosts |= _held_hosts(sibling, cfg.spread_by)
    return offers, hosts


def release(spec: dict[str, Any], namespace: str, name: str) -> None:
    """Give a claim back when the launch it was taken for did not happen."""
    cfg = SurgeConfig.from_spec(spec)
    if cfg is None:
        return
    _claims.get((namespace, cfg.group), {}).pop(name, None)


def reset() -> None:
    """Tests only."""
    _claims.clear()

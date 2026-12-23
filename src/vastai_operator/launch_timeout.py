"""Rentals that do not reach Running in time (``spec.launchTimeoutSeconds``).

A host can stay in ``loading`` for ever. The verdict is taken only on state just
read from Vast.ai and stored as ``status.launchTimedOut``. Metrics and VastAlert
read that field instead of comparing times themselves: after a downtime of the
operator the stored phase may be old, and the rental may be running by now.
"""

from __future__ import annotations

from typing import Any

from . import surge
from .operations import Ref
from .resolver import fetch_order_candidates, fetch_template, is_versioned
from .timeutils import seconds_since

DEFAULT_SECONDS = 1800


def timeout_seconds(spec: dict[str, Any]) -> int:
    return int(spec.get("launchTimeoutSeconds") or DEFAULT_SECONDS)


def verdict(
    spec: dict[str, Any], status: dict[str, Any], rental_id: int, phase: str, phase_since: str
) -> dict[str, Any]:
    """Status fields for a rental that Vast.ai reports in ``phase`` right now.

    The time counts from the launch. A rental that was Running before and loads
    again (a host reboot) gets the whole limit from the moment it went back, and
    so does one without a known launch time.
    """
    if phase == "Running":
        return {"lastRunningInstanceId": rental_id, "launchTimedOut": None}
    # status.phase covers a rental that ran before lastRunningInstanceId existed.
    ran = status.get("lastRunningInstanceId") == rental_id or status.get("phase") == "Running"
    fields: dict[str, Any] = {"lastRunningInstanceId": rental_id} if ran else {}
    ours = status.get("instanceId") == rental_id
    launched = status.get("lastLaunchTime") if ours and not ran else None
    waited = seconds_since(launched or phase_since) or 0.0
    late = phase == "Creating" and waited >= timeout_seconds(spec)
    return {**fields, "launchTimedOut": True if late else None}


def elsewhere(spec: dict[str, Any], status: dict[str, Any], ref: Ref) -> dict[str, set[Any]]:
    """Arguments for ``launch_instance`` that keep off the machine of this rental.

    Call it before the destroy: raises TemporaryError when there is no other
    offer or the VastTemplate cannot be used. The slow rental may still come up,
    which is better than none, or than the same machine again.
    """
    if not is_versioned(spec):
        fetch_template(ref.namespace, spec["templateRef"]["name"])
    order = spec["orderRef"]
    offers, hosts = surge.sibling_occupancy(spec, ref.namespace, ref.name)
    if status.get("offerId") is not None:
        offers = offers | {int(status["offerId"])}
    if status.get("machineId") is not None:
        hosts = hosts | {("machineId", int(status["machineId"]))}
    where: dict[str, set[Any]] = {
        "exclude_offers": offers,
        "exclude_hosts": hosts,
        # A pin may be this rental's or already taken; use the whole pool.
        "avoid_offers": {int(order["offerId"])} if order.get("offerId") is not None else set(),
    }
    fetch_order_candidates(
        ref.namespace, order["name"], offer_id=order.get("offerId"),
        exclude=where["exclude_offers"], avoid=where["avoid_offers"],
        exclude_hosts=where["exclude_hosts"],
    )
    return where

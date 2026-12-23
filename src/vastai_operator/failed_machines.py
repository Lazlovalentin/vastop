"""Machines that failed recently, remembered per VastOrder.

Entries live in ``VastOrder.status.failedMachines``: every launch reads that
object anyway, so all VastInstances renting through the Order share them
without another API call, and they survive a restart of the operator.

A remembered machine is ranked last, never dropped, so a small market still
serves. Among remembered machines the one that failed longest ago comes first.

The match is on the machine, not on the host: a Vast.ai host is an account that
can own many machines, and a broken GPU, disk or Docker says nothing about the
others. ``hostId`` is stored for people, who can use ``placement.excludeHosts``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Iterable, Mapping
from typing import Any, cast

from kubernetes import client as k8s_client

from .config import CONFIG
from .timeutils import seconds_since

logger = logging.getLogger(__name__)

MAX_ENTRIES = 50
_MAX_REASON = 200
_WRITE_ATTEMPTS = 5


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def _current(order_status: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Entries that have not expired."""
    return [
        entry for entry in order_status.get("failedMachines") or []
        if (age := seconds_since(entry.get("failedAt"))) is not None
        and age < CONFIG.failed_machine_seconds
    ]


def recent(order_status: Mapping[str, Any]) -> dict[int, str]:
    """machineId -> time of its last failure."""
    return {int(e["machineId"]): str(e["failedAt"]) for e in _current(order_status)}


def rank(
    offers: Iterable[dict[str, Any]],
    order_status: Mapping[str, Any],
    avoid: set[int] | frozenset[int] = frozenset(),
) -> list[dict[str, Any]]:
    """``status.matchingOffers`` entries, remembered machines last. Before them
    come the offers in ``avoid``; otherwise the Order's own ranking is kept."""
    failed = recent(order_status)
    return sorted(
        offers, key=lambda o: (failed.get(o.get("machineId") or 0, ""), int(o["id"]) in avoid)
    )


async def remember(
    namespace: str, status: Mapping[str, Any], reason: str, *, replacement: bool = False
) -> None:
    """Store that the machine of the serving rental, or of its replacement,
    failed. Never raises: a lost entry must not stop the launch that follows."""
    keys = (
        ("rolloverMachineId", "rolloverHostId", "rolloverResolvedOrder", "rolloverLaunchTime")
        if replacement
        else ("machineId", "hostId", "resolvedOrder", "lastLaunchTime")
    )
    machine_id, host_id, order, launched_at = (status.get(key) for key in keys)
    if machine_id is None or not order or CONFIG.failed_machine_seconds <= 0:
        return
    entry: dict[str, Any] = {
        "machineId": int(machine_id),
        "reason": reason[:_MAX_REASON],
        "failedAt": dt.datetime.now(dt.UTC).isoformat(),
    }
    if host_id is not None:
        entry["hostId"] = int(host_id)
    # The rental may come from an Order the spec no longer names.
    order_name = str(order).split("@", 1)[0]
    try:
        stored = await asyncio.to_thread(_store, namespace, order_name, entry, launched_at)
    except Exception as exc:  # the old rental is already gone: launch anyway
        logger.warning("Failed machine %s not remembered: %s", machine_id, type(exc).__name__)
        return
    if stored:
        logger.info("Machine %s ranks last in VastOrder %s: %s", machine_id, order_name, reason)


def _store(
    namespace: str, order_name: str, entry: dict[str, Any], launched_at: str | None
) -> bool:
    """Read, change and write back with compare-and-swap: several instances
    share the list, and a patch replaces it as a whole."""
    target: dict[str, Any] = {
        "group": CONFIG.api_group,
        "version": CONFIG.api_version,
        "namespace": namespace,
        "plural": "vastorders",
        "name": order_name,
    }
    for _ in range(_WRITE_ATTEMPTS):
        order = cast(dict[str, Any], _custom().get_namespaced_custom_object(**target))
        entries = _current(order.get("status") or {})
        if _already_stored(entries, entry["machineId"], launched_at):
            return False
        others = [e for e in entries if e["machineId"] != entry["machineId"]]
        body = {
            "metadata": {"resourceVersion": order["metadata"]["resourceVersion"]},
            "status": {"failedMachines": [*others, entry][-MAX_ENTRIES:]},
        }
        try:
            _custom().patch_namespaced_custom_object_status(**target, body=body)
            return True
        except k8s_client.ApiException as exc:
            if exc.status != 409:
                raise
    logger.warning("VastOrder %s keeps changing; failed machine not remembered", order_name)
    return False


def _already_stored(
    entries: list[dict[str, Any]], machine_id: int, launched_at: str | None
) -> bool:
    """The same rental failed once: a retried recreate must not write again."""
    failed = next((e["failedAt"] for e in entries if e["machineId"] == machine_id), None)
    since_failure, since_launch = seconds_since(failed), seconds_since(launched_at)
    return since_failure is not None and since_launch is not None and since_failure < since_launch

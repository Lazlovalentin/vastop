"""Durable intent for paid launches, and settling launches with no known outcome.

Before a rental is created, ``VastInstance.status.operation`` records what is
about to be rented and the unique label the rental will carry. The status
write that stores the new instance id removes the record in the same patch.
Handlers of one object run one at a time (:func:`exclusive`): each reads the
live object and writes its result before the next one starts. kopf's own
``status`` is a live view that changes under a running handler, and its patch
is applied after the handler returned, so neither is safe to decide on.

A record that is still there therefore means: a create was (maybe) sent and
nobody wrote down the result. :func:`settle` looks the label up on Vast.ai and
adopts the rental, or waits, or -- once a late create can no longer appear --
drops the record. A create is never simply repeated.

Rentals that carry this object's UID but are recorded nowhere stop every new
launch until a person removes them: nothing here can tell which one is wanted.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast
from weakref import WeakValueDictionary

import kopf
from kubernetes import client as k8s_client

from .config import CONFIG
from .labels import owner_uid, rental_label
from .resolver import OrderPick, TemplateSpec
from .timeutils import seconds_since
from .vast_client import VastClient

logger = logging.getLogger(__name__)

SERVING = "serving"
REPLACEMENT = "replacement"
OBSERVE_ONLY = "ObserveOnly"

_WRITE_ATTEMPTS = 3
_ID_FIELDS = ("instanceId", "rolloverInstanceId")


class OperationPending(kopf.TemporaryError):
    """An earlier create has no known outcome yet."""


class OperationBlocked(kopf.TemporaryError):
    """Rentals exist that this controller cannot attribute; a person must look."""


class LaunchRefused(kopf.TemporaryError):
    """The object changed under the handler; launching now could rent twice."""


@dataclass(frozen=True)
class Ref:
    """Identity of one VastInstance (or VastInstanceGroup). The UID tells a
    recreated object of the same name apart from the one that rented the machine."""

    namespace: str
    name: str
    uid: str
    plural: str = CONFIG.kind_plural


def ever_launched(status: dict[str, Any]) -> bool:
    """False only when no create call can ever have been sent for this object."""
    return any(
        status.get(key)
        for key in ("launchAttempted", "operation", "lastLaunchTime", "resolvedTemplate",
                    *_ID_FIELDS)
    )


def observe_only(spec: dict[str, Any]) -> bool:
    return spec.get("managementPolicy") == OBSERVE_ONLY


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def _target(ref: Ref) -> dict[str, Any]:
    return {
        "group": CONFIG.api_group,
        "version": CONFIG.api_version,
        "namespace": ref.namespace,
        "plural": ref.plural,
        "name": ref.name,
    }


async def read_live(ref: Ref) -> dict[str, Any]:
    """The object as the API server has it now; kopf's copy may lag behind."""
    target = _target(ref)
    try:
        obj = await asyncio.to_thread(lambda: _custom().get_namespaced_custom_object(**target))
    except k8s_client.ApiException as exc:
        raise LaunchRefused(f"cannot read VastInstance: {exc.status}", delay=30) from exc
    live = cast(dict[str, Any], obj)
    if live["metadata"].get("uid") != ref.uid:
        raise LaunchRefused("VastInstance was recreated under the same name", delay=30)
    return live


@dataclass(frozen=True)
class RecordedLaunch:
    """A create that may have been sent and has no recorded result yet."""

    uid: str
    label: str
    cost: Any  # USD per hour as recorded; not checked


async def recorded_launches() -> list[RecordedLaunch]:
    """Of all VastInstances. Older records count as "nothing was rented", as in
    :func:`settle`."""
    listing = await asyncio.to_thread(
        lambda: _custom().list_cluster_custom_object(
            group=CONFIG.api_group, version=CONFIG.api_version, plural=CONFIG.kind_plural
        )
    )
    launches = []
    for obj in cast(dict[str, Any], listing)["items"]:
        operation = (obj.get("status") or {}).get("operation")
        if not operation:
            continue
        age = seconds_since(operation.get("startedAt"))
        if age is None or age < CONFIG.create_settle_seconds:
            launches.append(RecordedLaunch(
                str(obj["metadata"]["uid"]), str(operation.get("label")), operation.get("costPerHour")
            ))
    return launches


_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


@asynccontextmanager
async def exclusive(ref: Ref, patch: kopf.Patch | None = None) -> AsyncIterator[dict[str, Any]]:
    """Run alone on this VastInstance, on a snapshot of the live object.

    What the handler put into ``patch.status`` is stored before the lock is
    released, also when it failed.
    """
    async with _locks.setdefault(ref.uid, asyncio.Lock()):
        live = await read_live(ref)
        live.setdefault("status", {})
        try:
            yield live
        finally:
            if patch is not None and patch.status:
                await _flush(ref, patch)


async def _flush(ref: Ref, patch: kopf.Patch) -> None:
    fields = dict(patch.status)
    try:
        version = await _write_status(ref, fields, None)
    except LaunchRefused as exc:
        logger.warning("Status of %s/%s not stored yet: %s", ref.namespace, ref.name, exc)
        return  # still in the patch: kopf stores it
    if version is None:
        logger.warning("%s/%s was recreated; dropping its old status", ref.namespace, ref.name)
    for key in fields:
        del patch.status[key]


async def _write_status(
    ref: Ref, fields: dict[str, Any], resource_version: str | None
) -> str | None:
    """Merge-patch the status; returns the new resourceVersion, None on conflict."""
    metadata = {"uid": ref.uid}
    if resource_version is not None:
        metadata["resourceVersion"] = resource_version
    body = {"metadata": metadata, "status": fields}
    target = _target(ref)
    try:
        obj = await asyncio.to_thread(
            lambda: _custom().patch_namespaced_custom_object_status(**target, body=body)
        )
    except k8s_client.ApiException as exc:
        if exc.status == 409:
            return None
        raise LaunchRefused(f"cannot write the status: {exc.status}", delay=30) from exc
    return str(cast(dict[str, Any], obj)["metadata"]["resourceVersion"])


async def store(ref: Ref, fields: dict[str, Any]) -> None:
    """Write status fields now, not with the handler's result."""
    await _write_status(ref, fields, None)


def rental_record(template: TemplateSpec, pick: OrderPick) -> dict[str, Any]:
    return {
        "offerId": pick.offer_id,
        "hostId": pick.host_id,
        "machineId": pick.machine_id,
        "resolvedTemplate": template.resolved_marker,
        "resolvedTemplateHash": template.template_hash_id,
        "templateBinding": template.binding,
        "launchRequest": template.launch_request,
        "launchRevision": template.launch_revision,
        "resolvedOrder": pick.resolved_marker,
    }


def serving_status(rental: dict[str, Any], instance_id: int, launched_at: str) -> dict[str, Any]:
    """Status of a VastInstance whose serving rental was just created."""
    return {
        **rental,
        "instanceId": instance_id,
        "phase": "Creating",
        "message": f"Provisioning from offer {rental['offerId']}",
        "lastLaunchTime": launched_at,
        # New rental, new worker: forget previous health observations.
        "workerHealthy": None,
        "healthFailureCount": 0,
        "healthExternalPort": None,
        "launchTimedOut": None,
        "operation": None,
        "spendLimit": None,
    }


def replacement_status(
    rental: dict[str, Any],
    instance_id: int,
    launched_at: str,
    reason: str,
    require_healthy: bool,
) -> dict[str, Any]:
    """Status after renting a replacement next to the serving rental."""
    return {
        **{f"rollover{key[0].upper()}{key[1:]}": value for key, value in rental.items()},
        "rolloverInstanceId": instance_id,
        "rolloverLaunchTime": launched_at,
        "rolloverReason": reason,
        "rolloverRequireHealthy": require_healthy,
        "operation": None,
        "spendLimit": None,
    }


def wrong_template(binding: dict[str, Any] | None, rented_hash: Any) -> bool:
    """Whether a rental reports another template than the version it is for."""
    return bool(binding and rented_hash and rented_hash != binding["hashId"])


def _adopted_status(operation: dict[str, Any], instance_id: int) -> dict[str, Any]:
    rental = dict(operation["rental"])
    launched_at = str(operation["startedAt"])
    if operation["slot"] == REPLACEMENT:
        return replacement_status(
            rental, instance_id, launched_at,
            str(operation["reason"]), bool(operation["requireHealthy"]),
        )
    return serving_status(rental, instance_id, launched_at)


def unrecorded(rows: list[dict[str, Any]], uid: str, status: dict[str, Any]) -> list[int]:
    """Rentals labelled with ``uid`` that the status does not account for."""
    known = {int(status[key]) for key in _ID_FIELDS if status.get(key)}
    pending = (status.get("operation") or {}).get("label")
    return sorted(
        int(row["id"])
        for row in rows
        if owner_uid(row.get("label")) == uid
        and int(row["id"]) not in known
        and row.get("label") != pending
    )


async def find_unrecorded(client: VastClient, ref: Ref, status: dict[str, Any]) -> list[int]:
    """Same, using one shared inventory per sync interval; a hit is confirmed live."""
    rows = await client.list_instances(max_age=CONFIG.sync_interval_seconds)
    if not unrecorded(rows, ref.uid, status):
        return []
    live = (await read_live(ref)).get("status") or {}
    return unrecorded(await client.list_instances(), ref.uid, live)


def blocked_message(ids: list[int]) -> str:
    return (
        f"Vast.ai instances {ids} carry this VastInstance's label but are not in its status; "
        "destroy the surplus ones or remove their label. No new rentals until then"
    )


@dataclass
class Journal:
    """Records the intent of one launch. ``seen`` is the status the handler
    based its decision on."""

    ref: Ref
    slot: str
    seen: dict[str, Any]
    reason: str = ""
    require_healthy: bool = False
    # Number of the last launch this object tried; part of a worker's identity.
    generation: int = field(default=0, init=False)
    _version: str | None = field(default=None, init=False)

    async def open(self, client: VastClient) -> None:
        """Refuse to launch unless the live object still allows it."""
        status = await self._check_live()
        ids = unrecorded(await client.list_instances(), self.ref.uid, status)
        if ids:
            raise OperationBlocked(blocked_message(ids), delay=60)

    async def _check_live(self) -> dict[str, Any]:
        live = await read_live(self.ref)
        status: dict[str, Any] = live.get("status") or {}
        if live["metadata"].get("deletionTimestamp"):
            raise LaunchRefused("VastInstance is being deleted", delay=30)
        if observe_only(live.get("spec") or {}):
            raise LaunchRefused("managementPolicy is ObserveOnly", delay=30)
        if status.get("operation"):
            raise OperationPending("an earlier launch is not settled yet", delay=30)
        for key in _ID_FIELDS:
            if status.get(key) and status[key] != self.seen.get(key):
                raise LaunchRefused(f"status.{key} is already {status[key]}", delay=30)
        self._version = str(live["metadata"]["resourceVersion"])
        self.generation = int(status.get("launchGeneration") or 0)
        return status

    async def begin(self, rental: dict[str, Any], cost: float | None = None) -> str:
        """Store the intent; returns the label the rental must carry.

        ``cost`` (USD per hour) counts against the spend limits until the rental
        is listed, also for an operator that takes over."""
        operation_id = uuid.uuid4().hex[:12]
        operation = {
            "id": operation_id,
            "slot": self.slot,
            "label": rental_label(self.ref.name, self.ref.uid, operation_id),
            "startedAt": dt.datetime.now(dt.UTC).isoformat(),
            "reason": self.reason,
            "requireHealthy": self.require_healthy,
            "rental": rental,
            "costPerHour": cost,
        }
        for _ in range(_WRITE_ATTEMPTS):
            version = await _write_status(
                self.ref,
                {"operation": operation, "launchAttempted": True,
                 "launchGeneration": self.generation + 1, **self._pins(rental)},
                self._version,
            )
            if version is not None:
                self._version = version
                self.generation += 1
                return str(operation["label"])
            await self._check_live()  # somebody wrote in between: still allowed?
        raise LaunchRefused("VastInstance keeps changing; launch postponed", delay=15)

    def _pins(self, rental: dict[str, Any]) -> dict[str, Any]:
        """The binding to launch from, kept also when this launch fails, and the
        one it replaces."""
        binding, active = rental.get("templateBinding"), self.seen.get("templateBinding")
        pins = {"candidateTemplateBinding": binding} if binding else {}
        if active and active != binding:
            pins["previousTemplateBinding"] = active
        return pins

    async def rejected(self) -> None:
        """Vast.ai refused the create, so nothing was rented."""
        self._version = await _write_status(self.ref, {"operation": None}, None)

    async def not_sent(self) -> None:
        """The create never left this process. If somebody changed the object
        since, the record is theirs to settle."""
        await _write_status(self.ref, {"operation": None}, self._version)


async def settle(client: VastClient, ref: Ref) -> dict[str, Any] | None:
    """Find out what became of a recorded launch.

    Returns the status fields of the adopted rental, or None when nothing is
    pending any more. Raises OperationPending / OperationBlocked otherwise.
    """
    live = await read_live(ref)
    operation = (live.get("status") or {}).get("operation")
    if not operation:
        return None
    rows = [r for r in await client.list_instances() if r.get("label") == operation["label"]]
    if len(rows) > 1:
        raise OperationBlocked(blocked_message(sorted(int(r["id"]) for r in rows)), delay=60)
    if rows:
        expected = operation["rental"].get("machineId")
        actual = rows[0].get("machine_id")
        if expected and actual and int(expected) != int(actual):
            raise OperationBlocked(blocked_message([int(rows[0]["id"])]), delay=60)
        if wrong_template(operation["rental"].get("templateBinding"),
                          rows[0].get("template_hash_id")):
            raise OperationBlocked(blocked_message([int(rows[0]["id"])]), delay=60)
        return _adopted_status(operation, int(rows[0]["id"]))

    age = seconds_since(operation.get("startedAt"))
    if age is not None and age < CONFIG.create_settle_seconds:
        raise OperationPending(
            f"create on offer {operation['rental']['offerId']} has no known outcome; "
            f"checking for up to {int(CONFIG.create_settle_seconds)}s",
            delay=30,
        )
    version = str(live["metadata"]["resourceVersion"])
    if await _write_status(ref, {"operation": None}, version) is None:
        raise OperationPending("VastInstance changed while settling a launch", delay=15)
    return None

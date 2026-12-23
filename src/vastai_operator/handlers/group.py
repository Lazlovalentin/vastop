"""Handlers for VastInstanceGroup — a replica set of VastInstances on one Order.

The controller owns N child VastInstance objects (via ownerReferences) and
spreads them across DISTINCT offers from the referenced VastOrder's
``status.matchingOffers`` — cheapest-first, skipping offers already pinned by a
sibling (variant B). A child whose pinned offer drops out of the pool (taken by
someone else) before it launches is reassigned to the next free offer, which
also defuses the single-instance "bad offer trap".

All lifecycle (launch, health, rollover, recreate, delete) stays in the
VastInstance controller; this module only manages the set, the offer
assignment and which child gets a changed spec when (rollout.py).
Deleting the group garbage-collects the children, whose finalizers destroy the
Vast.ai rentals.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any, cast

import kopf
from kubernetes import client as k8s_client

from .. import failed_machines, operations, releases
from ..config import CONFIG
from ..operations import Journal, Ref
from ..placement import Placement, spread_key, without_excluded
from ..releases import TemplateUnresolved, launch_request
from ..resolver import is_versioned, resolve_api_key
from ..rollout import APPLIED, RESERVED, Revision
from ..surge import RENTED_FIELDS, launching
from ..vast_client import VastClient

GROUP = CONFIG.api_group
VERSION = CONFIG.api_version
PLURAL = "vastinstancegroups"
CHILD_PLURAL = "vastinstances"
LABEL = "vast.ai/group"


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _child_name(group: str, index: int) -> str:
    return f"{group}-{index}"


def _child_body(
    group: str,
    uid: str,
    child: str,
    namespace: str,
    spec: dict[str, Any],
    order_name: str,
    offer_id: int,
    surge_spec: dict[str, Any],
    revision: Revision,
) -> dict[str, Any]:
    child_spec: dict[str, Any] = dict(revision.spec)
    child_spec["orderRef"] = {"name": order_name, "offerId": int(offer_id)}
    child_spec["surge"] = surge_spec
    if spec.get("apiKeySecretRef"):
        child_spec["apiKeySecretRef"] = spec["apiKeySecretRef"]
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "VastInstance",
        "metadata": {
            "name": child,
            "namespace": namespace,
            "labels": {LABEL: group},
            "annotations": {APPLIED: revision.applied},
            "ownerReferences": [
                {
                    "apiVersion": f"{GROUP}/{VERSION}",
                    "kind": "VastInstanceGroup",
                    "name": group,
                    "uid": uid,
                    "controller": True,
                    "blockOwnerDeletion": True,
                }
            ],
        },
        "spec": child_spec,
    }


def _list_children(namespace: str, group: str) -> dict[str, dict[str, Any]]:
    resp = _custom().list_namespaced_custom_object(
        group=GROUP,
        version=VERSION,
        namespace=namespace,
        plural=CHILD_PLURAL,
        label_selector=f"{LABEL}={group}",
    )
    return {item["metadata"]["name"]: item for item in resp.get("items", [])}


def _child_offers(child: dict[str, Any]) -> set[int]:
    """Every offer a child holds: its pin, what it rents, and a replacement's."""
    status = child.get("status") or {}
    held = {_child_offer(child), status.get("offerId"), status.get("rolloverOfferId")}
    return {int(o) for o in held if o is not None}


def _child_offer(child: dict[str, Any]) -> int | None:
    raw = ((child.get("spec") or {}).get("orderRef") or {}).get("offerId")
    return int(raw) if raw is not None else None


@dataclass(frozen=True)
class Pool:
    """The Order's advertised offers, best-first with failed machines last, and
    its spread rule."""

    offers: list[dict[str, Any]]
    spread_by: tuple[str, ...]

    @property
    def ids(self) -> list[int]:
        return [int(o["id"]) for o in self.offers]

    def entry(self, offer_id: int | None) -> dict[str, Any] | None:
        return next((o for o in self.offers if int(o["id"]) == offer_id), None)


def _order_pool(namespace: str, order_name: str) -> Pool | None:
    """Offers the Order currently advertises, or None if it can't be read yet."""
    try:
        order = cast(
            dict[str, Any],
            _custom().get_namespaced_custom_object(
                group=GROUP,
                version=VERSION,
                namespace=namespace,
                plural="vastorders",
                name=order_name,
            ),
        )
    except k8s_client.ApiException:
        return None
    status = order.get("status") or {}
    offers = [o for o in status.get("matchingOffers") or [] if o.get("id") is not None]
    try:
        spread = Placement.from_spec(order.get("spec") or {}).spread_by
    except ValueError:
        spread = ()  # the Order controller reports the bad placement itself
    offers = without_excluded(offers, order.get("spec") or {})
    return Pool(failed_machines.rank(offers, status), spread)


def _child_spread_keys(child: dict[str, Any], pool: Pool) -> set[tuple[Any, ...]]:
    """Machines/hosts a child occupies: what it rents now (status, also the
    replacement during a rollover), else the offer it is pinned to."""
    if not pool.spread_by:
        return set()
    status = child.get("status") or {}
    keys: set[tuple[Any, ...]] = {
        (field, status[key])
        for field in pool.spread_by
        for key in RENTED_FIELDS.get(field, ())
        if status.get(key) is not None
    }
    keys.update(
        (field, held) for field in pool.spread_by
        if (held := launching(status, field)) is not None
    )
    if not keys:
        entry = pool.entry(_child_offer(child))
        if entry:
            keys.update(spread_key(entry, pool.spread_by))
    return keys


@kopf.on.create(GROUP, VERSION, PLURAL)
async def on_create(patch: kopf.Patch, **_: Any) -> None:
    patch.status["phase"] = "Pending"
    patch.status["message"] = "Initializing replica set"


async def _pin_template(spec: dict[str, Any], ref: Ref) -> dict[str, Any] | None:
    """The one template all children of this revision must get.

    Stored before any child hears of the revision, so that a child created
    later -- also by a restarted operator -- is held to the same template.
    None for a VastTemplate and for ObserveOnly, which launches nothing.
    """
    wanted = Revision.of(spec).spec
    if not is_versioned(wanted) or operations.observe_only(wanted):
        return None
    status = (await operations.read_live(ref)).get("status") or {}
    current: dict[str, Any] | None = status.get("templateBinding")
    request = launch_request(wanted)
    if current and status.get("launchRequest") == request:
        return current
    if spec.get("apiKeySecretRef"):
        wanted = {**wanted, "apiKeySecretRef": spec["apiKeySecretRef"]}
    client = VastClient(api_key=resolve_api_key(wanted, ref.namespace))
    template = await releases.resolve(client, wanted, Journal(ref, operations.SERVING, status))
    fields: dict[str, Any] = {"templateBinding": template.binding, "launchRequest": request}
    if current and current != template.binding:
        fields["previousTemplateBinding"] = current
    await operations.store(ref, fields)
    return template.binding


@kopf.timer(GROUP, VERSION, PLURAL, interval=CONFIG.sync_interval_seconds, idle=5)
async def reconcile(
    spec: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    uid: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    desired = max(0, int(spec.get("replicas", 1)))
    order_name = (spec.get("orderRef") or {}).get("name")
    if not order_name:
        patch.status["phase"] = "Failed"
        patch.status["message"] = "spec.orderRef.name is required"
        return

    nested = sorted(RESERVED & set(spec.get("instanceTemplate") or {}))
    if nested:
        patch.status["phase"] = "Failed"
        patch.status["message"] = (
            f"spec.instanceTemplate must not set {', '.join(nested)}; nothing is changed until then"
        )
        return

    pool = _order_pool(namespace, order_name)
    if pool is None:
        patch.status["phase"] = "Degraded"
        patch.status["message"] = f"VastOrder {order_name} not readable yet"
        return

    children = _list_children(namespace, name)
    # 1. Scale down: drop children beyond the desired index range.
    children = _scale_down(namespace, name, children, desired, logger)
    surge_spec = _surge_spec(name, spec, pool)
    _sync_surge(namespace, children, surge_spec, logger)
    try:
        revision = Revision.of(spec, await _pin_template(spec, Ref(namespace, name, uid, PLURAL)))
    except TemplateUnresolved as exc:
        logger.warning("Children stay as they are: %s", exc)
        unconfirmed = Revision.of(spec)
        _write_status(patch, desired, desired, children, 0, unconfirmed)
        if patch.status["phase"] == "Ready":
            patch.status["phase"] = "Updating"
        patch.status["message"] = str(exc)
        return
    for cname, change in revision.next_changes(children, surge_spec["maxSurge"]):
        _patch_child(namespace, cname, change, logger)
        logger.info("Child %s gets the current spec of the group", cname)

    # 2. Free pool = advertised offers not pinned by a surviving child and,
    #    with spreadBy, not on a machine/host a surviving child occupies.
    pool_ids = pool.ids
    pinned = {o for c in children.values() for o in _child_offers(c)}
    free = _Free(pool, pinned, children)

    # 3. Scale up (create missing) + heal (reassign not-yet-launched children
    #    whose pinned offer left the pool).
    created = 0
    for i in range(desired):
        cname = _child_name(name, i)
        child = children.get(cname)
        if child is None:
            if not free:
                continue  # not enough distinct offers -> Degraded below
            _create_child(
                namespace, name, uid, cname, spec, order_name, free.take(), surge_spec, logger,
                revision,
            )
            created += 1
            continue
        if free and _needs_offer(child, pool_ids):
            _patch_child_offer(namespace, cname, free.take(), logger)

    _write_status(patch, desired, free.placeable, children, created, revision)


def _scale_down(
    namespace: str,
    group: str,
    children: dict[str, dict[str, Any]],
    desired: int,
    logger: logging.Logger,
) -> dict[str, dict[str, Any]]:
    """Delete children beyond the desired index range; returns the survivors."""
    wanted = {_child_name(group, i) for i in range(desired)}
    for cname in children.keys() - wanted:
        _delete_child(namespace, cname, logger)
    return {cname: child for cname, child in children.items() if cname in wanted}


def _sync_surge(
    namespace: str,
    children: dict[str, dict[str, Any]],
    surge_spec: dict[str, Any],
    logger: logging.Logger,
) -> None:
    """Children created before maxSurge/spreadBy existed or changed get the
    current surge settings; the VastInstance reads them on each launch."""
    for cname, child in children.items():
        current = (child.get("spec") or {}).get("surge") or {}
        if current != surge_spec:
            # A merge patch removes a setting only with an explicit null.
            removed = dict.fromkeys(current.keys() - surge_spec.keys())
            _patch_child_spec(namespace, cname, {"surge": {**removed, **surge_spec}}, logger)


def _needs_offer(child: dict[str, Any], pool_ids: Any) -> bool:
    """Not launched yet, and its pinned offer is missing or was taken."""
    status = child.get("status") or {}
    if status.get("instanceId") or status.get("operation"):
        return False
    offer = _child_offer(child)
    return offer is None or offer not in pool_ids


def _surge_spec(group: str, spec: dict[str, Any], pool: Pool) -> dict[str, Any]:
    surge_spec = {
        "group": group,
        "maxSurge": max(1, int(spec.get("maxSurge", 1))),
        "spreadBy": list(pool.spread_by),
    }
    if spec.get("maxHourlyCostUSD") is not None:
        surge_spec["maxHourlyCostUSD"] = spec["maxHourlyCostUSD"]
    return surge_spec


class _Free:
    """Offers still assignable, best-first, honouring spreadBy as they go."""

    def __init__(self, pool: Pool, pinned: set[int], children: dict[str, dict[str, Any]]) -> None:
        self._pool = pool
        self._used: set[tuple[Any, ...]] = set()
        for child in children.values():
            self._used |= _child_spread_keys(child, pool)
        self._ids = [oid for oid in pool.ids if oid not in pinned]
        # Replicas this pool can hold: launched children (their offers have
        # usually left the search) plus distinct free offers under spreadBy.
        launched = [c for c in children.values() if (c.get("status") or {}).get("instanceId")]
        self.placeable = len(launched) + _count_spread(
            Pool([e for e in pool.offers if self._fits_entry(e)], pool.spread_by),
            exclude=pinned,
        )

    def __bool__(self) -> bool:
        return any(self._fits(oid) for oid in self._ids)

    def _fits(self, offer_id: int) -> bool:
        return self._fits_entry(self._pool.entry(offer_id) or {})

    def _fits_entry(self, entry: dict[str, Any]) -> bool:
        return not set(spread_key(entry, self._pool.spread_by)) & self._used

    def take(self) -> int:
        """The best free offer; it and its machine/host are used from now on."""
        for oid in self._ids:
            if self._fits(oid):
                self._ids.remove(oid)
                entry = self._pool.entry(oid) or {}
                self._used |= set(spread_key(entry, self._pool.spread_by))
                return oid
        raise IndexError("no free offer")


def _count_spread(pool: Pool, exclude: set[int] | frozenset[int] = frozenset()) -> int:
    offers = [e for e in pool.offers if int(e["id"]) not in exclude]
    if not pool.spread_by:
        return len(offers)
    used: set[tuple[Any, ...]] = set()
    count = 0
    for entry in offers:
        keys = set(spread_key(entry, pool.spread_by))
        if keys & used:
            continue
        used |= keys
        count += 1
    return count


def _write_status(
    patch: kopf.Patch,
    desired: int,
    placeable: int,
    children: dict[str, dict[str, Any]],
    created: int,
    revision: Revision,
) -> None:
    ready = sum(
        1
        for c in children.values()
        if (c.get("status") or {}).get("phase") == "Running"
    )
    patch.status["replicas"] = desired
    patch.status["readyReplicas"] = ready
    waiting = revision.outdated(children)
    patch.status["updatedReplicas"] = len(children) - len(waiting)
    patch.status["instances"] = [
        {
            "name": c["metadata"]["name"],
            "offerId": _child_offer(c),
            "phase": (c.get("status") or {}).get("phase"),
            "instanceId": (c.get("status") or {}).get("instanceId"),
        }
        for c in sorted(children.values(), key=lambda c: c["metadata"]["name"])
    ]
    patch.status["lastSyncTime"] = _now()
    if ready >= desired and waiting and revision.replaces_rentals:
        patch.status["phase"] = "Updating"
        patch.status["message"] = (
            f"{len(children) - len(waiting)}/{desired} replicas updated; "
            f"{revision.describe(children)}"
        )
    elif ready >= desired:
        patch.status["phase"] = "Ready"
        patch.status["message"] = f"{ready}/{desired} replicas running"
    elif placeable < desired:
        patch.status["phase"] = "Degraded"
        patch.status["message"] = (
            f"only {placeable} placeable offers for {desired} replicas"
        )
    else:
        patch.status["phase"] = "Scaling"
        patch.status["message"] = (
            f"{ready}/{desired} running; {created} launching"
        )
    _show_refusals(patch, children, missing=ready < desired)


def _show_refusals(
    patch: kopf.Patch, children: dict[str, dict[str, Any]], *, missing: bool
) -> None:
    """Launches of the children that a spend limit refused; they retry themselves."""
    refused = {
        name: held["message"]
        for name, child in sorted(children.items())
        if (held := (child.get("status") or {}).get("spendLimit"))
    }
    if not refused:
        return
    name, message = next(iter(refused.items()))
    if missing:
        patch.status["phase"] = "Degraded"
    patch.status["message"] += (
        f"; spend limit refuses launches of {len(refused)} replicas, {name}: {message}"
    )


def _create_child(
    namespace: str,
    group: str,
    uid: str,
    child: str,
    spec: dict[str, Any],
    order_name: str,
    offer_id: int,
    surge_spec: dict[str, Any],
    logger: logging.Logger,
    revision: Revision,
) -> None:
    body = _child_body(
        group, uid, child, namespace, spec, order_name, offer_id, surge_spec, revision
    )
    try:
        _custom().create_namespaced_custom_object(
            group=GROUP,
            version=VERSION,
            namespace=namespace,
            plural=CHILD_PLURAL,
            body=body,
        )
        logger.info("Created child %s on offer %s", child, offer_id)
    except k8s_client.ApiException as exc:
        if exc.status == 409:
            return  # already exists (race) — next tick reconciles
        raise kopf.TemporaryError(f"Create child {child} failed: {exc}", delay=30) from exc


def _patch_child_offer(
    namespace: str, child: str, offer_id: int, logger: logging.Logger
) -> None:
    _patch_child_spec(namespace, child, {"orderRef": {"offerId": int(offer_id)}}, logger)
    logger.info("Reassigned child %s to offer %s", child, offer_id)


def _patch_child_spec(
    namespace: str, child: str, spec_patch: dict[str, Any], logger: logging.Logger
) -> None:
    _patch_child(namespace, child, {"spec": spec_patch}, logger)


def _patch_child(
    namespace: str, child: str, body: dict[str, Any], logger: logging.Logger
) -> None:
    try:
        _custom().patch_namespaced_custom_object(
            group=GROUP,
            version=VERSION,
            namespace=namespace,
            plural=CHILD_PLURAL,
            name=child,
            body=body,
        )
    except k8s_client.ApiException as exc:
        logger.warning("Patch child %s failed: %s", child, exc)


def _delete_child(namespace: str, child: str, logger: logging.Logger) -> None:
    try:
        _custom().delete_namespaced_custom_object(
            group=GROUP,
            version=VERSION,
            namespace=namespace,
            plural=CHILD_PLURAL,
            name=child,
        )
        logger.info("Deleted child %s (scale down)", child)
    except k8s_client.ApiException as exc:
        if exc.status != 404:
            logger.warning("Delete child %s failed: %s", child, exc)

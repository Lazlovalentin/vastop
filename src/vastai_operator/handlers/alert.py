"""Handlers for VastAlert — watch a VastInstance and recreate its rental on events.

Notifications are not sent from here: ``metrics.py`` exposes the state of every
VastInstance and Prometheus alerts on it.

The alert controller runs a periodic timer that:
  1. Reads the referenced VastInstance via the k8s API.
  2. Compares its current ``status.phase`` / ``status.instanceId`` to what we
     last observed (stored in ``VastAlert.status``).
  3. Classifies any change as one of the events from ``spec.events`` and, if
     within cooldown, defers it. Otherwise recreates the rental if
     ``spec.actions.recreate`` is set, and keeps trying until that worked.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import kopf
from kubernetes import client as k8s_client

from .. import failed_machines, launch_timeout, operations, releases, spend, surge
from ..config import CONFIG
from ..launcher import LaunchError, check_budget, launch_instance, was_launched
from ..problems import (
    LAUNCH_TIMED_OUT,
    OPERATION_BLOCKED,
    RENTAL_EXPIRED,
    SPEND_LIMIT_REACHED,
    current_problems,
    lost_rental,
    machine_at_fault,
)
from ..resolver import resolve_api_key
from ..timeutils import seconds_since
from ..vast_client import VastAPIError, VastClient

GROUP = CONFIG.api_group
VERSION = CONFIG.api_version
PLURAL = "vastalerts"
# WorkerHealthy is a recovery, OperationBlocked needs a person.
NEVER_RECREATE = {"WorkerHealthy", OPERATION_BLOCKED}


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def _read_instance(namespace: str, name: str) -> dict[str, Any] | None:
    try:
        return _custom().get_namespaced_custom_object(
            group=CONFIG.api_group,
            version=CONFIG.api_version,
            namespace=namespace,
            plural="vastinstances",
            name=name,
        )
    except k8s_client.ApiException as exc:
        if exc.status == 404:
            return None
        raise kopf.TemporaryError(
            f"Cannot read VastInstance {namespace}/{name}: {exc}", delay=30
        ) from exc


def _classify_failed_phase(
    status: dict[str, Any], last_phase: Any, enabled: set[str]
) -> str | None:
    """Disambiguate a Failed phase into Terminated / RentalExpired / Failed."""
    if "not found on vast.ai" in str(status.get("message") or "").lower():
        if RENTAL_EXPIRED in enabled and lost_rental(status) == RENTAL_EXPIRED:
            return RENTAL_EXPIRED
        # An expired rental is gone too, for alerts that only ask for this.
        if "InstanceTerminated" in enabled:
            return "InstanceTerminated"
    if "InstanceFailed" in enabled and last_phase != "Failed":
        return "InstanceFailed"
    return None


def _classify_worker_health(
    status: dict[str, Any], prev: dict[str, Any], enabled: set[str]
) -> str | None:
    """Fire on a workerHealthy flip. `None` (never probed) fires nothing."""
    cur = status.get("workerHealthy")
    last = prev.get("lastObservedWorkerHealthy")
    if cur is False and last is not False and "WorkerUnhealthy" in enabled:
        return "WorkerUnhealthy"
    if cur is True and last is False and "WorkerHealthy" in enabled:
        return "WorkerHealthy"
    return None


def _classify_event(
    enabled: set[str],
    prev: dict[str, Any],
    current_instance: dict[str, Any] | None,
) -> str | None:
    """Return the event name to fire, or None if nothing meaningful happened."""
    last_phase = prev.get("lastObservedPhase")
    last_id = prev.get("lastObservedInstanceId")

    if current_instance is None:
        if last_id is not None and "InstanceTerminated" in enabled:
            return "InstanceTerminated"
        return None

    status = current_instance.get("status") or {}
    cur_phase = status.get("phase")
    cur_id = status.get("instanceId")

    if cur_phase == "Failed":
        event = _classify_failed_phase(status, last_phase, enabled)
        if event:
            return event

    if cur_phase == "Stopped" and last_phase != "Stopped" and "InstanceStopped" in enabled:
        return "InstanceStopped"

    # Lost id entirely → terminated. An id *change* to a new valid id is a
    # planned replacement (rollover / drift / alert recreate) and must not fire.
    if last_id and not cur_id and "InstanceTerminated" in enabled:
        return "InstanceTerminated"

    if (
        LAUNCH_TIMED_OUT in enabled & current_problems(status)
        and not prev.get("lastObservedLaunchTimedOut")
    ):
        return LAUNCH_TIMED_OUT

    worker_event = _classify_worker_health(status, prev, enabled)
    if worker_event:
        return worker_event

    # Last: it never recreates, so it must not hide an event that does.
    if (
        status.get("operationBlocked")
        and not prev.get("lastObservedOperationBlocked")
        and "OperationBlocked" in enabled
    ):
        return "OperationBlocked"
    return None


def _within_cooldown(
    status: dict[str, Any], cooldown_seconds: int, event: str
) -> bool:
    if cooldown_seconds <= 0:
        return False
    last_event = status.get("lastEvent")
    last_time = status.get("lastEventTime")
    if last_event != event or not last_time:
        return False
    try:
        last_dt = dt.datetime.fromisoformat(last_time)
    except ValueError:
        return False
    return (dt.datetime.now(dt.UTC) - last_dt).total_seconds() < cooldown_seconds


async def _do_recreate(
    *,
    namespace: str,
    instance_name: str,
    instance_obj: dict[str, Any] | None,
    logger: logging.Logger,
) -> int | None:
    if instance_obj is None:
        logger.warning("Cannot recreate: VastInstance %s no longer exists", instance_name)
        return None
    ref = operations.Ref(namespace, instance_name, str(instance_obj["metadata"]["uid"]))
    observed = (instance_obj.get("status") or {}).get("instanceId")
    async with operations.exclusive(ref) as live:
        if live["status"].get("instanceId") != observed:
            logger.info("VastInstance %s was already replaced; not recreating", instance_name)
            return None
        # The event was seen before the lock; the rental may have recovered since.
        if _still_broken(instance_obj.get("status") or {}) and not _still_broken(live["status"]):
            logger.info("VastInstance %s recovered by now; not recreating", instance_name)
            return None
        try:
            return await _recreate(ref, live["spec"], live["status"], logger)
        except spend.SpendLimitReached as exc:
            await operations.store(ref, {"spendLimit": spend.refusal_status(exc)})
            raise


async def _is_running(client: VastClient, instance_id: int) -> bool:
    try:
        state = await client.get_instance(instance_id)
    except VastAPIError as exc:
        raise kopf.TemporaryError(f"Cannot read the rental: {exc}", delay=60) from exc
    return state is not None and state.status.lower() == "running"


async def _recreate(
    ref: operations.Ref,
    instance_spec: dict[str, Any],
    instance_status: dict[str, Any],
    logger: logging.Logger,
) -> int | None:
    namespace, instance_name = ref.namespace, ref.name

    # One owner per relaunch. With restartPolicy: Always the VastInstance
    # controller replaces the rental itself, and an instance that lost its id
    # mid-replacement is relaunched by its sync timer. Launching here as well
    # would rent a second machine for the same instance.
    if instance_spec.get("restartPolicy") == "Always":
        logger.info("VastInstance %s self-heals (restartPolicy=Always); not recreating", instance_name)
        return None
    if not instance_status.get("instanceId") and was_launched(instance_status):
        logger.info("VastInstance %s relaunch is pending in its controller; not recreating", instance_name)
        return None

    if operations.observe_only(instance_spec):
        logger.info("VastInstance %s is ObserveOnly; not recreating", instance_name)
        return None
    if instance_status.get("operation") or instance_status.get("operationBlocked"):
        logger.info("VastInstance %s has an unsettled launch; not recreating", instance_name)
        return None

    # The launch may leave a group's pin (failed machine): stay off the siblings.
    # Read before the destroy, so a failed read changes nothing.
    sibling_offers, sibling_hosts = surge.sibling_occupancy(instance_spec, namespace, ref.name)
    lost_offer = instance_status.get("offerId")
    where: dict[str, set[Any]] = {
        "exclude_offers": sibling_offers,
        "exclude_hosts": sibling_hosts,
        "avoid_offers": set() if lost_offer is None else {int(lost_offer)},
    }

    # The old rental may still be running (e.g. WorkerUnhealthy fires while
    # the container is up). Destroy it first so we don't pay for two.
    old_id = instance_status.get("instanceId")
    template = offers = None
    if old_id:
        client = VastClient(
            api_key=resolve_api_key(instance_spec, namespace), owner_uid=ref.uid
        )
        if LAUNCH_TIMED_OUT in current_problems(instance_status):
            # The status may be from before a downtime of the operator.
            if await _is_running(client, int(old_id)):
                logger.info("VastInstance %s runs by now; not recreating", instance_name)
                return None
            where = launch_timeout.elsewhere(instance_spec, instance_status, ref)
        journal = operations.Journal(ref, operations.SERVING, instance_status)
        template = await releases.prepare(client, instance_spec, journal)
        problem = ", ".join(sorted(current_problems(instance_status)))
        at_fault = bool(problem) and machine_at_fault(instance_status)
        offers = await check_budget(
            client, instance_spec, journal,
            where=where, machine_failed=at_fault, template=template,
        )
        try:
            await client.destroy_instance(int(old_id))
        except VastAPIError as exc:
            # It may still be running; launching now would pay for two.
            raise kopf.TemporaryError(f"Destroy before recreate failed: {exc}", delay=60) from exc
        logger.info("Destroyed stale Vast.ai instance %s before recreate", old_id)
        if at_fault:
            await failed_machines.remember(namespace, instance_status, problem)

    try:
        result = await launch_instance(
            instance_spec, namespace,
            journal=operations.Journal(ref, operations.SERVING, instance_status),
            template=template, offers=offers, **where,
        )
    except LaunchError as exc:
        raise kopf.TemporaryError(f"Recreate failed: {exc}", delay=60) from exc

    launched = operations.serving_status(
        operations.rental_record(result.template, result.order),
        result.instance_id,
        dt.datetime.now(dt.UTC).isoformat(),
    )
    launched["message"] = f"Recreated by VastAlert from offer {result.offer_id}"
    body = {"status": launched}
    _custom().patch_namespaced_custom_object_status(
        group=CONFIG.api_group,
        version=CONFIG.api_version,
        namespace=namespace,
        plural="vastinstances",
        name=instance_name,
        body=body,
    )
    logger.info("Recreated VastInstance %s as Vast instance %s", instance_name, result.instance_id)
    return result.instance_id


@kopf.on.create(GROUP, VERSION, PLURAL)
async def on_create(
    patch: kopf.Patch,
    **_: Any,
) -> None:
    patch.status["phase"] = "Watching"
    patch.status["recreateCount"] = 0


@kopf.timer(
    GROUP,
    VERSION,
    PLURAL,
    interval=30.0,
    idle=10,
)
async def watch(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    instance_name = spec["instanceRef"]["name"]
    interval = float(spec.get("pollIntervalSeconds", 30))

    # Honor per-alert poll throttle (kopf timer is a 30s floor; spec only slows).
    elapsed = seconds_since(status.get("lastEventTime") or status.get("lastObservedAt"))
    if elapsed is not None and elapsed < interval - 1:
        return

    instance_obj = _read_instance(namespace, instance_name)
    instance_status = (instance_obj or {}).get("status") or {}

    enabled = set(spec.get("events") or ["InstanceTerminated", "RentalExpired"])
    recreate = bool((spec.get("actions") or {}).get("recreate", False))
    pending = status.get("pendingRecreate")
    retry = bool(pending and recreate and _still_broken(instance_status))
    event = pending if retry else _classify_event(enabled, status, instance_obj)

    patch.status["lastObservedAt"] = dt.datetime.now(dt.UTC).isoformat()
    if pending and not retry:
        patch.status["pendingRecreate"] = None

    cooldown = int(spec.get("cooldownSeconds", 300))
    if event is not None and not retry and _within_cooldown(status, cooldown, event):
        # Deferred, not dropped: the observed state is left as it was, so the
        # same transition is still a transition on the first tick after the
        # cooldown. Recording it here would consume the edge and the event
        # (and its recreate) would never fire.
        logger.debug("Event %s deferred by cooldown", event)
        return

    patch.status["lastObservedPhase"] = instance_status.get("phase")
    patch.status["lastObservedInstanceId"] = instance_status.get("instanceId")
    patch.status["lastObservedWorkerHealthy"] = instance_status.get("workerHealthy")
    patch.status["lastObservedLaunchTimedOut"] = (
        LAUNCH_TIMED_OUT in current_problems(instance_status)
    )
    patch.status["lastObservedOperationBlocked"] = bool(instance_status.get("operationBlocked"))

    if event is None:
        patch.status["phase"] = "Watching"
        return

    patch.status["phase"] = "Triggered"
    patch.status["lastEvent"] = event
    patch.status["lastEventTime"] = patch.status["lastObservedAt"]
    patch.status["message"] = f"Fired {event} for instance {instance_name}"

    # Notably InstanceStopped is eligible: Vast.ai PAUSES outbid interruptible
    # instances instead of destroying them, so spot keepalive alerts rely on it.
    if not recreate or event in NEVER_RECREATE:
        return
    # Kept until the recreate went through. The observed state above is stored
    # also when it fails, and the failed attempt may already have changed the
    # phase, so the event itself would not be seen again.
    patch.status["pendingRecreate"] = event
    if instance_status.get("operation") or instance_status.get("operationBlocked"):
        patch.status["message"] = f"{event}: recreate waits for an unsettled launch"
        return
    try:
        new_id = await _do_recreate(
            namespace=namespace,
            instance_name=instance_name,
            instance_obj=instance_obj,
            logger=logger,
        )
    except (kopf.TemporaryError, kopf.PermanentError) as exc:
        patch.status["message"] = f"{event}: recreate failed: {exc}"
        # Always temporary: a permanent error would stop this timer for good.
        raise kopf.TemporaryError(str(exc), delay=getattr(exc, "delay", None) or 60) from exc
    patch.status["pendingRecreate"] = None
    if new_id is not None:
        patch.status["lastRecreateTime"] = patch.status["lastObservedAt"]
        patch.status["recreateCount"] = int(status.get("recreateCount") or 0) + 1
        patch.status["lastObservedInstanceId"] = new_id


def _still_broken(instance_status: dict[str, Any]) -> bool:
    return bool(
        current_problems(instance_status) - {OPERATION_BLOCKED, SPEND_LIMIT_REACHED}
    )

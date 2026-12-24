"""Handlers for VastInstance — resolve Template+Order then launch a Vast.ai instance."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import kopf

from .. import enrollment, failed_machines, launch_timeout, operations, releases, spend, surge
from ..cloudflare import routes
from ..config import CONFIG
from ..health import HealthCheckConfig, probe
from ..launcher import LaunchError, LaunchResult, check_budget, launch_instance, was_launched
from ..operations import Journal, OperationBlocked, OperationPending, Ref
from ..problems import (
    INSTANCE_TERMINATED,
    OPERATION_BLOCKED,
    RENTAL_EXPIRED,
    SPEND_LIMIT_REACHED,
    WORKER_UNHEALTHY,
    WRONG_TEMPLATE,
    current_problems,
    machine_at_fault,
)
from ..releases import TemplateUnresolved, launch_request
from ..resolver import (
    DiskTooSmall,
    OrderPick,
    TemplateSpec,
    fetch_template,
    is_versioned,
    resolve_api_key,
)
from ..spend import LaunchHeld, SpendLimitReached
from ..timeutils import seconds_since
from ..vast_client import InstanceState, NotOwnedError, VastAPIError, VastClient


@dataclass(frozen=True)
class RolloverConfig:
    """Graceful pre-expiry replacement of a rental.

    When the current rental has less than ``before_expiry_seconds`` of
    lifetime left, a replacement instance is launched alongside it. The old
    rental is destroyed only after the replacement reports healthy
    (``require_healthy`` + spec.healthCheck), or reaches Running when no
    health check is configured.
    """

    before_expiry_seconds: int = 600
    require_healthy: bool = True

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> RolloverConfig | None:
        raw = spec.get("rollover")
        # An empty `rollover: {}` block still enables the feature with
        # defaults; only an absent key or `enabled: false` disables it.
        if raw is None or raw.get("enabled") is False:
            return None
        return cls(
            before_expiry_seconds=int(raw.get("beforeExpirySeconds", 600)),
            require_healthy=bool(raw.get("requireHealthy", True)),
        )


_log = logging.getLogger(__name__)

REASON_EXPIRY = "Expiry"
REASON_BLUE_GREEN = "BlueGreen"
# A refused launch is tried again at least once in this time; a refusal that is
# older belongs to a launch nobody wants any more. VastAlert writes some too.
SPEND_LIMIT_STALE_SECONDS = max(180.0, 3 * CONFIG.sync_interval_seconds)


@dataclass(frozen=True)
class Replacement:
    """Why a second rental is launched next to the serving one."""

    reason: str
    require_healthy: bool
    message: str
    # False for a changed manifest: a rental that already runs it is kept.
    always: bool = True
    # What a refused launch means for the worker; put before the refusal.
    at_stake: str = ""


class SameLaunchError(Exception):
    """The changed manifest gives the launch the rental already has."""

    def __init__(self, template: TemplateSpec) -> None:
        super().__init__("the rental already runs this configuration")
        self.template = template


@dataclass(frozen=True)
class UpdateStrategy:
    """How a VastInstance reacts to a templateRef/orderRef change or template drift.

    ``Recreate`` (default) destroys the rental, then launches a new one.
    ``BlueGreen`` launches the new ("green") rental alongside the old
    ("blue") one, waits until green is Running and — when health-gated —
    passes spec.healthCheck through its public IP, then destroys blue. If
    green doesn't get ready within ``timeout_seconds`` it is destroyed and
    blue keeps serving.
    """

    type: str = "Recreate"
    require_healthy: bool = True
    timeout_seconds: int = 1800

    @property
    def blue_green(self) -> bool:
        return self.type == "BlueGreen"

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> UpdateStrategy:
        raw = spec.get("updateStrategy") or {}
        return cls(
            type=str(raw.get("type", "Recreate")),
            require_healthy=bool(raw.get("requireHealthy", True)),
            timeout_seconds=int(raw.get("timeoutSeconds", 1800)),
        )


@dataclass(frozen=True)
class RestartConfig:
    """Self-healing policy (``spec.restartPolicy``).

    ``Never`` (default) only mirrors state: a lost rental stays ``Failed`` until
    something else acts. ``Always`` makes this controller relaunch the instance
    when the rental is gone, when the worker health probe has settled on
    unhealthy, or when Vast.ai has reported it stopped/failed for longer than
    ``grace_seconds`` (a short host blip must not cost a rental).
    ``min_interval_seconds`` is the floor between two launches, so a template
    that can never come up does not burn through offers in a tight loop.
    """

    policy: str = "Never"
    grace_seconds: int = 300
    min_interval_seconds: int = 300

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> RestartConfig:
        return cls(
            policy=str(spec.get("restartPolicy") or "Never"),
            grace_seconds=int(spec.get("restartGraceSeconds", 300)),
            min_interval_seconds=int(spec.get("minRestartIntervalSeconds", 300)),
        )

    @property
    def enabled(self) -> bool:
        return self.policy == "Always"


GROUP = CONFIG.api_group
VERSION = CONFIG.api_version
PLURAL = "vastinstances"
# With a versioned templateRef these spec fields decide what the rental runs.
_VERSIONED_LAUNCH_FIELDS = {("templateRef",), ("onstartOverride",), ("envOverrides",)}


def _client_for(spec: dict[str, Any], ref: Ref) -> VastClient:
    return VastClient(api_key=resolve_api_key(spec, ref.namespace), owner_uid=ref.uid)


def _phase_from_status(status: str) -> str:
    s = status.lower()
    if s in {"running"}:
        return "Running"
    if s in {"loading", "scheduling", "created", "starting"}:
        return "Creating"
    if s in {"stopped", "exited", "offline"}:
        return "Stopped"
    if s in {"failed", "error"}:
        return "Failed"
    return "Creating"


async def _launch_and_patch(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
    *,
    avoid_offers: set[int] | frozenset[int] = frozenset(),
    where: dict[str, set[Any]] | None = None,
    template: TemplateSpec | None = None,
    offers: list[OrderPick] | None = None,
) -> LaunchResult:
    patch.status["phase"] = "Resolving"
    if where is None:
        # In a group, stay off the offers and hosts the sibling replicas hold.
        sibling_offers, sibling_hosts = surge.sibling_occupancy(spec, ref.namespace, ref.name)
        where = {"exclude_offers": sibling_offers, "avoid_offers": set(avoid_offers),
                 "exclude_hosts": sibling_hosts}
    try:
        with _refusal_shown(status, patch, ref):
            result = await launch_instance(
                spec, ref.namespace, journal=Journal(ref, operations.SERVING, status),
                template=template, offers=offers, **where,
            )
    except LaunchError as exc:
        raise kopf.TemporaryError(str(exc), delay=60) from exc
    except (SpendLimitReached, DiskTooSmall) as exc:
        patch.status["message"] = f"Not launched: {exc}"
        raise

    patch.status.update(
        operations.serving_status(
            operations.rental_record(result.template, result.order),
            result.instance_id,
            dt.datetime.now(dt.UTC).isoformat(),
        )
    )
    logger.info("VastInstance launched: %s", result.instance_id)
    return result


@kopf.on.create(GROUP, VERSION, PLURAL)
async def on_create(
    patch: kopf.Patch,
    namespace: str,
    name: str,
    uid: str,
    logger: logging.Logger,
    **_: Any,
) -> dict[str, Any]:
    ref = Ref(namespace, name, uid)
    async with operations.exclusive(ref, patch) as live:
        return await _create(live["spec"], live["status"], patch, ref, logger)


async def _create(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> dict[str, Any]:
    if operations.observe_only(spec):
        patch.status["phase"] = "Pending"
        patch.status["message"] = "ObserveOnly: nothing is launched"
        return {}
    if status.get("operation"):
        # An earlier attempt was cut off between the create and this status.
        await _settle(spec, patch, ref, logger)
    instance_id = patch.status.get("instanceId") or status.get("instanceId")
    if instance_id:
        return {"instanceId": instance_id}
    result = await _launch_and_patch(spec, status, patch, ref, logger)
    return {"offerId": result.offer_id, "instanceId": result.instance_id}


async def _settle(
    spec: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> bool:
    """Resolve the recorded launch. True = its rental was found and adopted."""
    adopted = await operations.settle(_client_for(spec, ref), ref)
    if adopted is None:
        return False
    patch.status.update(adopted)
    logger.warning(
        "Adopted rental %s from an interrupted launch",
        adopted.get("instanceId") or adopted.get("rolloverInstanceId"),
    )
    return True


def _built_from_refs(spec: dict[str, Any], status: dict[str, Any], prefix: str) -> bool:
    """Whether the rental recorded under ``prefix`` uses the refs of the spec."""
    order = str(status.get(prefix + "Order") or "").split("@", 1)[0]
    if order != spec["orderRef"]["name"]:
        return False
    if is_versioned(spec):
        request = "launchRequest" if prefix == "resolved" else "rolloverLaunchRequest"
        return bool(status.get(request) == launch_request(spec))
    # Any generation counts here; _check_template_drift compares those.
    name, _, generation = str(status.get(prefix + "Template") or "").partition("@")
    return name == spec["templateRef"]["name"] and not generation.startswith("v")


async def _already_replaced(
    spec: dict[str, Any], status: dict[str, Any], patch: kopf.Patch, ref: Ref
) -> bool:
    """kopf replays a change whose handler was cut off; do not carry it out twice."""
    green = status.get("rolloverInstanceId")
    if green and _built_from_refs(spec, status, "rolloverResolved"):
        return True
    if not _built_from_refs(spec, status, "resolved"):
        return False
    if green:  # changed back to what is serving: the replacement is obsolete
        await _destroy_or_retry(_client_for(spec, ref), int(green))
        _clear_rollover(patch)
    return True


@kopf.on.update(GROUP, VERSION, PLURAL)
async def on_update(
    diff: kopf.Diff,
    patch: kopf.Patch,
    namespace: str,
    name: str,
    uid: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    ref = Ref(namespace, name, uid)
    async with operations.exclusive(ref, patch) as live:
        await _update(live["spec"], live["status"], diff, patch, ref, logger)


async def _update(
    spec: dict[str, Any],
    status: dict[str, Any],
    diff: kopf.Diff,
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    if operations.observe_only(spec):
        return
    if not status.get("instanceId"):
        if _observe_only_lifted(diff) and not was_launched(status):
            # Nothing was ever launched here, so no other handler will do it.
            await _launch_and_patch(spec, status, patch, ref, logger)
        return

    changed = {tuple(d.field) for d in diff if d.field}
    watched: set[tuple[str, ...]] = {
        ("spec", "templateRef", "name"),
        ("spec", "templateRef", "version"),
        ("spec", "orderRef", "name"),
    }
    if is_versioned(spec):
        watched |= {d for d in changed if d[1:2] in _VERSIONED_LAUNCH_FIELDS}
    if not changed.intersection(watched):
        return

    if not spec.get("recreateOnRefChange", True):
        logger.warning("Refs changed but recreateOnRefChange=false; ignoring")
        return

    if status.get("operationBlocked"):
        raise kopf.TemporaryError(str(status["operationBlocked"]), delay=60)
    if status.get("operation") and await _settle(spec, patch, ref, logger):
        # The interrupted launch may be this very change; decide on the result.
        raise kopf.TemporaryError("adopted an interrupted launch", delay=5)
    if await _already_replaced(spec, status, patch, ref):
        return
    logger.info("Refs changed (%s); replacing instance %s", changed, status["instanceId"])
    try:
        await _replace_after_ref_change(spec, status, patch, ref, logger)
    except SameLaunchError as exc:
        _keep_rental(patch, exc, logger)


def _keep_rental(patch: kopf.Patch, same: SameLaunchError, logger: logging.Logger) -> None:
    patch.status["launchRequest"] = same.template.launch_request
    patch.status["launchRevision"] = same.template.launch_revision
    patch.status["templateBinding"] = same.template.binding
    patch.status["resolvedTemplate"] = same.template.resolved_marker
    patch.status["replacementWait"] = None
    logger.info("Not replacing: %s", same)


async def _refuse_same_launch(
    client: VastClient, spec: dict[str, Any], status: dict[str, Any],
    template: TemplateSpec | None,
) -> None:
    """A changed manifest that gives the launch the serving rental already has."""
    order = str(status.get("resolvedOrder") or "").split("@", 1)[0]
    if template is None or order != spec["orderRef"]["name"]:
        return
    revision = status.get("launchRevision")
    if revision is None and status.get("resolvedTemplateHash") == template.template_hash_id:
        state = await client.get_instance(int(status["instanceId"]))
        if state is not None and releases.runs_template(state, template):
            raise SameLaunchError(template)
    if revision is not None and template.launch_revision == revision:
        raise SameLaunchError(template)


async def _check_launchable(
    client: VastClient, spec: dict[str, Any], status: dict[str, Any], ref: Ref
) -> TemplateSpec | None:
    """Before destroying a rental to replace it: would the launch be allowed?"""
    return await releases.prepare(client, spec, Journal(ref, operations.SERVING, status))


@contextmanager
def _refusal_shown(
    status: dict[str, Any], patch: kopf.Patch, ref: Ref, at_stake: str = ""
) -> Iterator[None]:
    """A launch refused by a spend limit is a problem of this VastInstance."""
    try:
        yield
    except SpendLimitReached as exc:
        patch.status["spendLimit"] = spend.refusal_status(exc, at_stake)
        _note_events(status, patch, ref)
        raise


async def _check_budget(
    client: VastClient, spec: dict[str, Any], status: dict[str, Any], patch: kopf.Patch, ref: Ref,
    *, template: TemplateSpec | None, where: dict[str, set[Any]] | None = None,
    machine_failed: bool = False,
) -> list[OrderPick] | None:
    """The last check before a destroy: a refusal must not cost the rental."""
    try:
        with _refusal_shown(status, patch, ref, "The rental is kept instead of replaced: "):
            return await check_budget(
                client, spec, Journal(ref, operations.SERVING, status),
                where=where, machine_failed=machine_failed, template=template,
            )
    except LaunchHeld as exc:
        patch.status["replacementWait"] = str(exc)
        raise


def _observe_only_lifted(diff: kopf.Diff) -> bool:
    return any(
        tuple(d.field) == ("spec", "managementPolicy") and d.old == operations.OBSERVE_ONLY
        for d in diff
    )


async def _replace_after_ref_change(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    client = _client_for(spec, ref)
    strategy = UpdateStrategy.from_spec(spec)
    if strategy.blue_green:
        # A replacement already in flight was built from the old refs.
        stale = status.get("rolloverInstanceId")
        if stale:
            await _destroy_or_retry(client, int(stale))
            _clear_rollover(patch)
        granted = await _gated_replacement(
            spec, status, patch, ref,
            Replacement(REASON_BLUE_GREEN, strategy.require_healthy,
                        "Blue-green update after ref change", always=False),
        )
        if not granted:
            # Nothing was rented; kopf replays this diff after the delay.
            raise kopf.TemporaryError("waiting for a surge slot", delay=30)
        return

    template = await _check_launchable(client, spec, status, ref)
    await _refuse_same_launch(client, spec, status, template)
    offers = await _check_budget(client, spec, status, patch, ref, template=template)
    await client.destroy_instance(int(status["instanceId"]))
    patch.status["instanceId"] = None
    patch.status["phase"] = "Resolving"
    patch.status["message"] = "Recreating after ref change"
    try:
        await _launch_and_patch(
            spec, status, patch, ref, logger, template=template, offers=offers
        )
    except kopf.TemporaryError as exc:
        # The old rental is already destroyed. Raising would make kopf replay
        # this same diff later, by which time the sync timer has relaunched --
        # and the replay would destroy that fresh rental. Hand over instead:
        # instanceId is cleared, so sync_status owns the relaunch from here.
        logger.warning("Launch after ref change failed (%s); sync will relaunch", exc)


@kopf.on.delete(GROUP, VERSION, PLURAL)
async def on_delete(
    patch: kopf.Patch,
    namespace: str,
    name: str,
    uid: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """Destroy everything this object rented; the finalizer stays until then."""
    ref = Ref(namespace, name, uid)
    async with operations.exclusive(ref, patch) as live:
        await enrollment.remove_all(uid)
        if operations.observe_only(live["spec"]):
            logger.info("ObserveOnly: leaving the rental on Vast.ai")
        elif operations.ever_launched(live["status"]):
            await _destroy_all(live["spec"], live["status"], ref, logger)
        else:
            logger.info("Nothing was ever launched; nothing to destroy")


async def _destroy_all(
    spec: dict[str, Any], status: dict[str, Any], ref: Ref, logger: logging.Logger
) -> None:
    client = _client_for(spec, ref)
    adopted = await operations.settle(client, ref) or {}
    recorded = {
        int(source[key])
        for source in (status, adopted)
        for key in ("instanceId", "rolloverInstanceId")
        if source.get(key)
    }
    destroyed = set()
    for instance_id in sorted(recorded):
        try:
            await client.destroy_instance(instance_id)
            destroyed.add(instance_id)
            logger.info("Destroyed Vast.ai instance %s", instance_id)
        except NotOwnedError as exc:
            logger.warning("Left alone: %s", exc)

    rows = await client.list_instances()
    alive = sorted(destroyed & {int(row["id"]) for row in rows})
    if alive:
        raise kopf.TemporaryError(f"Vast.ai still lists instances {alive}", delay=15)
    leftover = operations.unrecorded(rows, ref.uid, {})
    if leftover:
        raise kopf.TemporaryError(
            f"Vast.ai instances {leftover} carry this VastInstance's label but it has no "
            "record of them; destroy them or remove the label to finish the deletion",
            delay=60,
        )


def _check_template_drift(
    spec: dict[str, Any],
    status: dict[str, Any],
    namespace: str,
) -> bool:
    """Return True if the referenced Template's generation has bumped since last launch."""
    if not spec.get("recreateOnTemplateUpdate", True):
        return False
    template_ref = spec.get("templateRef") or {}
    name = template_ref.get("name")
    if not name or is_versioned(spec):
        return False  # a version never changes; _refs_changed sees another one
    try:
        template = fetch_template(namespace, name)
    except kopf.TemporaryError:
        return False
    resolved = status.get("resolvedTemplate")
    if not resolved or resolved == template.resolved_marker:
        return False
    # A VastTemplate edit that does not change the Vast.ai template (policy,
    # retainPrevious, an adopted identical spec) bumps the generation but
    # leaves the hash: the rental already runs the right template.
    launched_hash = status.get("resolvedTemplateHash")
    return not (launched_hash and launched_hash == template.template_hash_id)


def _adopt_unchanged_template(
    spec: dict[str, Any], status: dict[str, Any], patch: kopf.Patch, namespace: str
) -> None:
    """Move the marker to the template's new generation when its hash is unchanged."""
    name = (spec.get("templateRef") or {}).get("name")
    launched_hash = status.get("resolvedTemplateHash")
    if not name or not launched_hash or is_versioned(spec):
        return
    try:
        template = fetch_template(namespace, name)
    except kopf.TemporaryError:
        return
    if (
        template.template_hash_id == launched_hash
        and status.get("resolvedTemplate") != template.resolved_marker
    ):
        patch.status["resolvedTemplate"] = template.resolved_marker


@kopf.timer(GROUP, VERSION, PLURAL, interval=CONFIG.sync_interval_seconds, idle=10)
async def sync_status(
    patch: kopf.Patch,
    namespace: str,
    name: str,
    uid: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    ref = Ref(namespace, name, uid)
    async with operations.exclusive(ref, patch) as live:
        await _reconcile_identities(live["spec"], live["status"], ref, logger)
        # The status now shows what an earlier tick rented, so its claim is over.
        surge.release(live["spec"], namespace, name)
        try:
            await _sync(live["spec"], live["status"], patch, ref, logger)
        except TemplateUnresolved as exc:
            # Raising would hold back the next ticks, which mirror the rental.
            # status.templateLookup says when to search again.
            logger.warning("Launch postponed: %s", exc)
        except LaunchHeld as exc:
            logger.warning("Nothing launched: %s", exc)


async def _reconcile_identities(
    spec: dict[str, Any], status: dict[str, Any], ref: Ref, logger: logging.Logger
) -> None:
    """Worker identities follow the rentals in the stored status. A failure here
    must not stop the mirroring of a running rental."""
    if not enrollment.enabled() or operations.observe_only(spec):
        return
    lost = bool(current_problems(status) & {INSTANCE_TERMINATED, RENTAL_EXPIRED})
    try:
        await enrollment.reconcile(_client_for(spec, ref), ref, status, lost=lost)
        await routes.reconcile(ref)
    except (enrollment.EnrollmentError, VastAPIError) as exc:
        logger.warning("Worker identities not up to date: %s", exc)


async def _sync(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    refused = seconds_since((status.get("spendLimit") or {}).get("refusedAt"))
    if refused is not None and refused > SPEND_LIMIT_STALE_SECONDS:
        patch.status["spendLimit"] = None
    if operations.observe_only(spec):
        await _observe(spec, status, patch, _client_for(spec, ref))
        _note_events(status, patch, ref)
        return
    if not await _may_launch(spec, status, patch, ref, logger):
        await _sync_without_launching(spec, status, patch, ref, logger)
        _note_events(status, patch, ref)
        return

    instance_id = status.get("instanceId")
    if not instance_id:
        await _relaunch_if_pending(spec, status, patch, ref, logger)
        return

    if status.get("replacementWait"):
        patch.status["replacementWait"] = None  # set again below if still waiting
    strategy = UpdateStrategy.from_spec(spec)
    replacement_started = False
    in_flight = bool(status.get("rolloverInstanceId"))
    drift = not in_flight and _drifted(spec, status, patch, ref.namespace)
    if drift and not strategy.blue_green and not _may_recreate(spec, status, patch, ref):
        drift = False
    if drift and strategy.blue_green:
        replacement_started = await _replace_after_drift(
            spec, status, patch, ref, strategy, logger
        )
    elif drift:
        try:
            await _recreate_after_drift(spec, status, patch, ref, logger)
            return
        except (TemplateUnresolved, LaunchHeld) as exc:
            logger.warning("Keeping instance %s: %s", instance_id, exc)
        except SameLaunchError as exc:
            _keep_rental(patch, exc, logger)
        surge.release(spec, ref.namespace, ref.name)

    client = _client_for(spec, ref)
    state: InstanceState | None = await client.get_instance(int(instance_id))
    restart = RestartConfig.from_spec(spec)
    if state is None:
        await _rental_gone(spec, status, patch, restart, client, ref, logger)
        return
    phase = _mirror_state(spec, status, patch, state)
    _note_events(status, patch, ref)

    # An in-flight rollover already has a replacement on the way; let it finish
    # rather than destroying the rental it is about to take over from.
    if restart.enabled and not in_flight and not replacement_started:
        reason = _restart_reason(restart, phase, status)
        timed_out = bool(patch.status.get("launchTimedOut"))
        if reason is None and timed_out:
            reason = f"not running within {launch_timeout.timeout_seconds(spec)}s"
        if reason is not None:
            await _restart(
                spec, status, patch, restart, ref, logger,
                reason=reason, client=client, destroy_id=int(instance_id), elsewhere=timed_out,
            )
            return

    if replacement_started:
        return  # green launched this tick; promotion is checked next sync
    await _maybe_rollover(spec, status, patch, state, client, ref, logger)


def _refs_changed(spec: dict[str, Any], status: dict[str, Any]) -> bool:
    """A ref change on_update did not act on (made during ObserveOnly, or while
    an older launch was still being settled)."""
    if not spec.get("recreateOnRefChange", True):
        return False
    order, template = status.get("resolvedOrder"), status.get("resolvedTemplate")
    if order and str(order).split("@", 1)[0] != (spec.get("orderRef") or {}).get("name"):
        return True
    versions = is_versioned(spec) or bool(status.get("templateBinding"))
    return versions and bool(template) and not _built_from_refs(spec, status, "resolved")


def _drifted(
    spec: dict[str, Any], status: dict[str, Any], patch: kopf.Patch, namespace: str
) -> bool:
    if _check_template_drift(spec, status, namespace) or _refs_changed(spec, status):
        return True
    _adopt_unchanged_template(spec, status, patch, namespace)
    return False


async def _observe(
    spec: dict[str, Any], status: dict[str, Any], patch: kopf.Patch, client: VastClient
) -> None:
    """ObserveOnly: mirror the rental, change nothing on Vast.ai.

    An external rental goes to ``observedInstanceId``, never ``instanceId``:
    everything that destroys or replaces works from ``instanceId``, so lifting
    ObserveOnly later cannot turn someone else's rental into ours.
    """
    external = spec.get("externalInstanceId")
    if external and status.get("observedInstanceId") != external:
        patch.status["observedInstanceId"] = external
        status = {**status, "phase": None}  # that was the phase of another rental
    instance_id = external or status.get("instanceId")
    if not instance_id:
        patch.status["message"] = "ObserveOnly: no rental to observe"
        return
    state = await client.get_instance(int(instance_id))
    if state is None:
        _set_phase(status, patch, "Failed")
        patch.status["message"] = f"Instance {instance_id} not found on Vast.ai"
        return
    _mirror_state(spec, status, patch, state)


async def _may_launch(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> bool:
    """False while an earlier launch is unsettled or unknown rentals exist.

    Runs before anything is destroyed for a recreate, so a blocked instance
    keeps the rental it has.
    """
    if status.get("observedInstanceId"):
        patch.status["observedInstanceId"] = None
    if status.get("operation"):
        await _try_settle(spec, patch, ref, logger)
        return False  # the next tick works from the settled status
    if not operations.ever_launched(status):
        return True  # nothing can be out there; on_create owns the launch
    try:
        surplus = await operations.find_unrecorded(_client_for(spec, ref), ref, status)
    except VastAPIError as exc:
        # Without the inventory a launch is not safe; mirroring still works.
        logger.warning("Cannot list rentals: %s", exc)
        return False
    if surplus:
        _hold_launches(status, patch, surplus, logger)
        return False
    for key in ("operationBlocked", "unrecordedRentals"):
        if status.get(key):
            patch.status[key] = None
    return True


async def _try_settle(
    spec: dict[str, Any], patch: kopf.Patch, ref: Ref, logger: logging.Logger
) -> None:
    try:
        await _settle(spec, patch, ref, logger)
    except OperationBlocked as exc:
        logger.warning("Launches blocked: %s", exc)
        patch.status["operationBlocked"] = str(exc)
    except (OperationPending, VastAPIError) as exc:
        logger.info("Launch not settled: %s", exc)


def _hold_launches(
    status: dict[str, Any], patch: kopf.Patch, surplus: list[int], logger: logging.Logger
) -> None:
    """A rental destroyed moments ago can still be listed: hold launches now,
    but call it blocked (and alert) only when it is there on the next tick."""
    if set(surplus) & set(status.get("unrecordedRentals") or []):
        message = operations.blocked_message(surplus)
        logger.error("Launches blocked: %s", message)
        patch.status["operationBlocked"] = message
    patch.status["unrecordedRentals"] = surplus


async def _sync_without_launching(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    """Mirror state and finish a replacement that is already rented."""
    settled = patch.status.get("instanceId") or patch.status.get("rolloverInstanceId")
    client = _client_for(spec, ref)
    if status.get("rolloverInstanceId") and not settled:
        await _finish_rollover(
            spec, status, patch, RolloverConfig.from_spec(spec), client, ref, logger
        )
    instance_id = status.get("instanceId")
    if not instance_id or patch.status.get("instanceId"):
        return
    state = await client.get_instance(int(instance_id))
    if state is not None:
        _mirror_state(spec, status, patch, state)
        return
    _set_phase(status, patch, "Failed")
    patch.status["message"] = f"Instance {instance_id} not found on Vast.ai"


def _may_recreate(
    spec: dict[str, Any], status: dict[str, Any], patch: kopf.Patch, ref: Ref
) -> bool:
    """In a group, a serving rental is given up only while enough siblings serve.
    A changed VastTemplate or policy version reaches all children at once."""
    if not surge.serving(status):
        return True
    granted, why = surge.acquire(spec, ref.namespace, ref.name, recreate=True)
    if not granted:
        patch.status["replacementWait"] = f"Recreate deferred: {why}"
    return granted


async def _replace_after_drift(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    strategy: UpdateStrategy,
    logger: logging.Logger,
) -> bool:
    """Launch a blue-green replacement for a changed template. True = launched."""
    marker = _live_template_marker(spec, ref.namespace)
    if marker and marker == status.get("blueGreenFailedTemplate"):
        # This template version already failed its blue-green gate; don't
        # relaunch every sync. A new template version retries.
        return False
    try:
        started = await _gated_replacement(
            spec, status, patch, ref,
            Replacement(REASON_BLUE_GREEN, strategy.require_healthy,
                        "Blue-green update after VastTemplate change", always=False),
        )
    except SameLaunchError as exc:
        _keep_rental(patch, exc, logger)
        return False
    except kopf.TemporaryError as exc:
        # Keep mirroring the serving rental; the next tick retries.
        logger.warning("Blue-green replacement not launched: %s", exc)
        patch.status["replacementWait"] = f"Replacement launch failed: {exc}"
        return False
    if started:
        logger.info(
            "VastTemplate drift detected (was %s); blue-green replacing instance %s",
            status.get("resolvedTemplate"), status.get("instanceId"),
        )
    return started


async def _recreate_after_drift(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    """Destroy the rental, then launch one from the changed template."""
    instance_id = int(status["instanceId"])
    logger.info(
        "VastTemplate drift detected (was %s); destroying instance %s and recreating",
        status.get("resolvedTemplate"),
        instance_id,
    )
    client = _client_for(spec, ref)
    template = await _check_launchable(client, spec, status, ref)
    await _refuse_same_launch(client, spec, status, template)
    offers = await _check_budget(client, spec, status, patch, ref, template=template)
    try:
        await client.destroy_instance(instance_id)
    except VastAPIError as exc:
        # An already-gone rental is not an error (destroy swallows 404), so
        # this one may still be running: launching now would pay for two.
        raise kopf.TemporaryError(
            f"Destroy failed during template-drift recreate: {exc}", delay=60
        ) from exc
    patch.status["instanceId"] = None
    patch.status["phase"] = "Resolving"
    patch.status["message"] = "Recreating after VastTemplate update"
    await _launch_and_patch(
        spec, status, patch, ref, logger, template=template, offers=offers
    )


async def _rental_gone(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    restart: RestartConfig,
    client: VastClient,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    """The serving rental no longer exists on Vast.ai (expired, reclaimed)."""
    if status.get("rolloverInstanceId"):
        # A replacement is on its way: promote it instead of restarting.
        await _finish_rollover(
            spec, status, patch, RolloverConfig.from_spec(spec), client, ref, logger
        )
        return
    _set_phase(status, patch, "Failed")
    patch.status["message"] = f"Instance {status['instanceId']} not found on Vast.ai"
    _note_events(status, patch, ref)
    if restart.enabled:
        await _restart(
            spec, status, patch, restart, ref, logger,
            reason="rental not found on Vast.ai",
        )


def _mirror_state(
    spec: dict[str, Any], status: dict[str, Any], patch: kopf.Patch, state: InstanceState
) -> str:
    """Copy the live rental state into status; returns the phase."""
    start_failure = _start_failure(state, status.get("templateBinding"))
    phase = "Failed" if start_failure else _phase_from_status(state.status)
    _set_phase(status, patch, phase)
    patch.status["publicIp"] = state.public_ip
    patch.status["sshPort"] = state.ssh_port
    patch.status["actualCostPerHour"] = state.dph_total
    patch.status["interruptible"] = state.is_bid
    patch.status["message"] = (
        f"Container failed to start: {start_failure}"
        if start_failure
        else f"Vast status: {state.status}"
    )
    since = patch.status.get("phaseTransitionTime") or status["phaseTransitionTime"]
    patch.status.update(launch_timeout.verdict(spec, status, state.id, phase, since))
    if patch.status["launchTimedOut"]:
        limit = launch_timeout.timeout_seconds(spec)
        patch.status["message"] = f"Not running within {limit}s; Vast status: {state.status}"
    patch.status["rentalEndTime"] = (
        dt.datetime.fromtimestamp(state.end_date, tz=dt.UTC).isoformat()
        if state.end_date
        else None
    )
    # Persist the external port for the health prober: the dedicated
    # probe_health timer runs much more often than this sync and must not
    # burn a Vast.ai API call per probe just to learn the port mapping.
    hc = HealthCheckConfig.from_spec(spec)
    external = state.external_port(hc.port) if hc is not None else None
    if external is not None:
        patch.status["healthExternalPort"] = external
    return phase


def _start_failure(state: InstanceState, binding: dict[str, Any] | None) -> str | None:
    if operations.wrong_template(binding, state.template_hash):
        return f"{WRONG_TEMPLATE} {state.template_hash}, not the requested version"
    return state.start_failure


def _set_phase(status: dict[str, Any], patch: kopf.Patch, phase: str) -> None:
    """Write the phase, stamping phaseTransitionTime only when it changes."""
    patch.status["phase"] = phase
    if status.get("phase") != phase or not status.get("phaseTransitionTime"):
        patch.status["phaseTransitionTime"] = dt.datetime.now(dt.UTC).isoformat()


def _note_events(status: dict[str, Any], patch: kopf.Patch, ref: Ref) -> None:
    """Store when a problem began, for alerting, and post a Kubernetes Event.

    Call it before repairing anything: a repair in the same tick hides the
    problem from every later reader of the status.
    """
    now = {**status, **patch.status}
    before, after = current_problems(status), current_problems(now)
    events = after - before
    if WORKER_UNHEALTHY in before and now.get("workerHealthy"):
        events.add("WorkerHealthy")
    # A refused launch can call this twice in one tick.
    stored, stamps = status.get("lastEvents") or {}, patch.status.get("lastEvents") or {}
    events -= {event for event in stamps if stamps[event] != stored.get(event)}
    if not events:
        return
    stamp = dt.datetime.now(dt.UTC).isoformat()
    patch.status["lastEvents"] = {
        **stored,
        **stamps,
        **dict.fromkeys(events, stamp),
    }
    target: Any = {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "VastInstance",
        "metadata": {"namespace": ref.namespace, "name": ref.name, "uid": ref.uid},
    }
    for event in sorted(events):
        detail = now.get("workerHealthMessage" if event.startswith("Worker") else "message")
        if event == OPERATION_BLOCKED:
            detail = now.get("operationBlocked")
        if event == SPEND_LIMIT_REACHED:
            detail = now["spendLimit"]["message"]
        kopf.event(
            target,
            type="Normal" if event == "WorkerHealthy" else "Warning",
            reason=event,
            message=str(detail),
        )


def _restart_reason(
    restart: RestartConfig, phase: str, status: dict[str, Any]
) -> str | None:
    """Why a still-existing rental should be replaced, or None to leave it."""
    if status.get("workerHealthy") is False:
        return "worker unhealthy"
    if phase in {"Stopped", "Failed"} and status.get("phase") == phase:
        held = seconds_since(status.get("phaseTransitionTime"))
        if held is not None and held >= restart.grace_seconds:
            return f"instance {phase.lower()} for {int(held)}s"
    return None


async def _restart(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    restart: RestartConfig,
    ref: Ref,
    logger: logging.Logger,
    *,
    reason: str,
    client: VastClient | None = None,
    destroy_id: int | None = None,
    elsewhere: bool = False,
) -> None:
    """Replace the rental: destroy the old one if it still exists, launch anew.

    With ``elsewhere`` only when another machine is on offer."""
    since_launch = seconds_since(status.get("lastLaunchTime"))
    if since_launch is not None and since_launch < restart.min_interval_seconds:
        wait = int(restart.min_interval_seconds - since_launch)
        patch.status["message"] = f"Restart pending ({reason}); backing off {wait}s"
        return

    where = None
    if elsewhere:
        try:
            where = launch_timeout.elsewhere(spec, status, ref)
        except kopf.TemporaryError as exc:
            patch.status["message"] = f"Restart pending ({reason}); keeping the rental: {exc}"
            return

    logger.warning("Restarting VastInstance: %s", reason)
    at_fault = machine_at_fault({**status, **patch.status})
    template = offers = None
    if client is not None and destroy_id is not None:
        template = await _check_launchable(client, spec, status, ref)
        offers = await _check_budget(
            client, spec, status, patch, ref,
            template=template, where=where, machine_failed=at_fault,
        )
        try:
            await client.destroy_instance(destroy_id)
        except VastAPIError as exc:
            raise kopf.TemporaryError(
                f"Destroy before restart failed: {exc}", delay=60
            ) from exc
    # Cleared before the launch so a failed launch leaves the instance in the
    # "pending relaunch" state that the next sync tick picks up.
    patch.status["instanceId"] = None
    patch.status["publicIp"] = None
    patch.status["restartCount"] = int(status.get("restartCount") or 0) + 1
    patch.status["lastRestartTime"] = dt.datetime.now(dt.UTC).isoformat()
    patch.status["lastRestartReason"] = reason
    if at_fault:
        await failed_machines.remember(ref.namespace, status, reason)
    # The machine that just failed us is not a good place for the next rental.
    await _launch_and_patch(
        spec, status, patch, ref, logger, avoid_offers=_rented_offers(status), where=where,
        template=template, offers=offers,
    )


async def _relaunch_if_pending(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    """Finish a replacement that destroyed the old rental but failed to launch.

    Every recreate path (template drift, ref change, restart) clears instanceId
    before launching. Without this the instance would sit without a rental
    forever, since nothing else looks at an instance that has no id. Runs
    regardless of restartPolicy: it completes an operation the controller
    itself started, it does not decide to replace anything.
    """
    if not was_launched(status):
        return  # first launch still belongs to on_create

    if status.get("rolloverInstanceId"):
        # A rollover replacement is already rented; promote it, don't add one.
        await _finish_rollover(
            spec, status, patch,
            RolloverConfig.from_spec(spec) or RolloverConfig(),
            _client_for(spec, ref), ref, logger,
        )
        return

    logger.info("VastInstance has no rental after a failed replacement; relaunching")
    await _launch_and_patch(spec, status, patch, ref, logger)


def _live_template_marker(spec: dict[str, Any], namespace: str) -> str | None:
    name = (spec.get("templateRef") or {}).get("name")
    if not name:
        return None
    if is_versioned(spec):
        return launch_request(spec)
    try:
        return fetch_template(namespace, name).resolved_marker
    except kopf.TemporaryError:
        return None


def _replacement_marker(status: dict[str, Any]) -> Any:
    """What :func:`_live_template_marker` returned when the replacement was started."""
    return status.get("rolloverLaunchRequest") or status.get("rolloverResolvedTemplate")


async def _destroy_or_retry(client: VastClient, instance_id: int) -> None:
    """Destroy a replacement, keeping its record until that worked: a rental
    that is forgotten here would be paid for and block later launches."""
    try:
        await client.destroy_instance(instance_id)
    except VastAPIError as exc:
        raise kopf.TemporaryError(
            f"Destroy of instance {instance_id} failed: {exc}", delay=60
        ) from exc


def _rented_offers(status: dict[str, Any]) -> set[int]:
    """Offers this VastInstance holds right now, never to be asked for again."""
    return {
        int(status[key])
        for key in ("offerId", "rolloverOfferId")
        if status.get(key) is not None
    }


async def _start_replacement(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    plan: Replacement,
) -> None:
    """Launch a replacement rental next to the current one (rollover slot)."""
    journal = Journal(
        ref, operations.REPLACEMENT, status,
        reason=plan.reason, require_healthy=plan.require_healthy,
    )
    template = None
    if is_versioned(spec):
        client = _client_for(spec, ref)
        template = await releases.resolve(client, spec, journal)
        if not plan.always:
            await _refuse_same_launch(client, spec, status, template)
    try:
        sibling_offers, sibling_hosts = surge.sibling_occupancy(spec, ref.namespace, ref.name)
        with _refusal_shown(status, patch, ref, plan.at_stake):
            result = await launch_instance(
                spec, ref.namespace, journal=journal, template=template,
                exclude_offers=_rented_offers(status) | sibling_offers
                | {int(o) for o in status.get("replacementFailedOffers") or []},
                exclude_hosts=sibling_hosts,
            )
    except LaunchError as exc:
        raise kopf.TemporaryError(f"Replacement launch failed: {exc}", delay=60) from exc

    patch.status.update(
        operations.replacement_status(
            operations.rental_record(result.template, result.order),
            result.instance_id,
            dt.datetime.now(dt.UTC).isoformat(),
            plan.reason,
            plan.require_healthy,
        )
    )
    patch.status["message"] = (
        f"{plan.message}: replacement {result.instance_id} launched, "
        f"waiting for it to become healthy"
    )


async def _maybe_rollover(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    state: InstanceState,
    client: VastClient,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    cfg = RolloverConfig.from_spec(spec)

    # Finish any in-flight replacement — a blue-green one runs even when
    # pre-expiry rollover is disabled.
    if status.get("rolloverInstanceId"):
        await _finish_rollover(spec, status, patch, cfg, client, ref, logger)
        return

    if cfg is None:
        return

    # Start a rollover only from a healthy steady state: the failure paths
    # (terminated, stopped, unhealthy) belong to VastAlert recreate.
    if _phase_from_status(state.status) != "Running" or state.end_date is None:
        return
    remaining = state.end_date - dt.datetime.now(dt.UTC).timestamp()
    if remaining > cfg.before_expiry_seconds:
        return

    logger.info(
        "Rental %s expires in %.0fs (<= %ds); launching replacement",
        state.id, remaining, cfg.before_expiry_seconds,
    )
    ends = dt.datetime.fromtimestamp(state.end_date, tz=dt.UTC).isoformat(timespec="minutes")
    try:
        await _gated_replacement(
            spec, status, patch, ref,
            Replacement(
                REASON_EXPIRY, cfg.require_healthy, "Rollover in progress",
                at_stake=f"The rental ends at {ends} and its worker is lost then, "
                         "because no replacement may be rented: ",
            ),
        )
    except (SpendLimitReached, DiskTooSmall) as exc:
        logger.error("Rental %s ends at %s without a replacement: %s", state.id, ends, exc)
        patch.status["replacementWait"] = f"Rental ends at {ends}, no replacement: {exc}"


async def _gated_replacement(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    plan: Replacement,
) -> bool:
    """_start_replacement behind the group's maxSurge. False = deferred."""
    granted, why = surge.acquire(spec, ref.namespace, ref.name)
    if not granted:
        _log.info("%s/%s replacement deferred: %s", ref.namespace, ref.name, why)
        # Not status.message: the live-state mirror rewrites that every tick.
        patch.status["replacementWait"] = f"{plan.message} deferred: {why}"
        return False
    patch.status["replacementWait"] = None
    try:
        await _start_replacement(spec, status, patch, ref, plan)
    except BaseException:
        surge.release(spec, ref.namespace, ref.name)
        raise
    return True


# A replacement whose host cannot start the container is retried elsewhere
# this many times before the update is given up.
MAX_REPLACEMENT_START_FAILURES = 3


async def _drop_failed_replacement(
    status: dict[str, Any],
    patch: kopf.Patch,
    client: VastClient,
    ref: Ref,
    state: InstanceState,
    reason: str,
    failure: str,
    logger: logging.Logger,
) -> None:
    """Destroy a replacement that will never start; the next tick tries another offer."""
    new_id = state.id
    await _destroy_or_retry(client, new_id)
    await _remember_replacement(status, ref, state, failure)
    failed = [int(o) for o in status.get("replacementFailedOffers") or []]
    if status.get("rolloverOfferId") is not None:
        failed.append(int(status["rolloverOfferId"]))
    failed = failed[-MAX_REPLACEMENT_START_FAILURES:]
    logger.warning("Replacement %s failed to start (%s); dropping it", new_id, failure)
    _clear_rollover(patch)
    if len(failed) >= MAX_REPLACEMENT_START_FAILURES and reason == REASON_BLUE_GREEN:
        patch.status["blueGreenFailedTemplate"] = _replacement_marker(status)
        patch.status["replacementFailedOffers"] = []
        patch.status["message"] = (
            f"Blue-green update aborted: {len(failed)} replacements failed to start"
        )
        return
    patch.status["replacementFailedOffers"] = failed
    patch.status["message"] = f"Replacement {new_id} failed to start ({failure}); retrying"


async def _remember_replacement(
    status: dict[str, Any], ref: Ref, state: InstanceState, failure: str
) -> None:
    seen = {
        "phase": _phase_from_status(state.status),
        "interruptible": state.is_bid,
        "message": failure,
    }
    if machine_at_fault(seen):
        await failed_machines.remember(
            ref.namespace, status, f"replacement: {failure}", replacement=True
        )


async def _replacement_ready(
    new_state: InstanceState,
    hc: HealthCheckConfig | None,
    require_healthy: bool,
    new_id: int,
    logger: logging.Logger,
) -> tuple[bool, int | None]:
    """Is the rollover replacement safe to promote? Returns (ready, externalPort).

    Ready = Running, and — when health-gated — passing its probe. The external
    port is returned even on an unhealthy probe so the caller can persist it.
    """
    if _phase_from_status(new_state.status) != "Running":
        return False, None
    if not (require_healthy and hc is not None):
        return True, None
    if not new_state.public_ip:
        return False, None
    external = new_state.external_port(hc.port) or hc.port
    healthy, detail = await probe(
        hc.url(new_state.public_ip, external), timeout_seconds=hc.timeout_seconds
    )
    if not healthy:
        logger.info("Rollover replacement %s not healthy yet: %s", new_id, detail)
    return healthy, external


async def _finish_rollover(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    cfg: RolloverConfig | None,
    client: VastClient,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    """Promote the replacement once it's ready; destroy the old rental.

    The old rental is kept alive until the replacement reports healthy —
    unless the old one already expired, in which case the replacement is
    promoted as-is (better a booting worker than none). A replacement that
    misses updateStrategy.timeoutSeconds is destroyed and the old rental keeps
    serving: a blue-green update ends there, a pre-expiry one tries another offer.
    """
    new_id = int(status["rolloverInstanceId"])
    reason = _rollover_reason(spec, status)
    new_state = await client.get_instance(new_id)
    if new_state is None:
        logger.warning("Rollover replacement %s disappeared; will relaunch", new_id)
        _clear_rollover(patch)
        return
    patch.status["rolloverCostPerHour"] = new_state.dph_total
    failure = _start_failure(new_state, status.get("rolloverTemplateBinding"))
    if failure:
        await _drop_failed_replacement(status, patch, client, ref, new_state, reason, failure, logger)
        return

    require_healthy = _requires_healthy(status, cfg)
    hc = HealthCheckConfig.from_spec(spec)
    health_gated = require_healthy and hc is not None
    ready, new_external = await _replacement_ready(
        new_state, hc, require_healthy, new_id, logger
    )

    raw_old_id = status.get("instanceId")
    old_id = int(raw_old_id) if raw_old_id else None
    old_state = await client.get_instance(old_id) if old_id is not None else None

    if not ready and old_state is not None:
        await _abort_if_timed_out(spec, status, patch, client, ref, new_state, reason, logger)
        return  # old still alive; keep waiting for the replacement

    if old_state is not None and old_id is not None:
        await client.destroy_instance(old_id)
        logger.info("Rollover complete: destroyed old rental %s", old_id)
    else:
        logger.warning(
            "Old rental %s already gone; promoting replacement %s immediately",
            old_id, new_id,
        )

    _promote_replacement(
        status, patch, new_state, reason, external=new_external, healthy=ready and health_gated
    )


def _requires_healthy(status: dict[str, Any], cfg: RolloverConfig | None) -> bool:
    """The gate the replacement was launched with, else the current rollover spec."""
    stored = status.get("rolloverRequireHealthy")
    if stored is not None:
        return bool(stored)
    return cfg.require_healthy if cfg is not None else True


async def _abort_if_timed_out(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    client: VastClient,
    ref: Ref,
    state: InstanceState,
    reason: str,
    logger: logging.Logger,
) -> None:
    """Give up a replacement that missed updateStrategy.timeoutSeconds."""
    timeout = UpdateStrategy.from_spec(spec).timeout_seconds
    elapsed = seconds_since(status.get("rolloverLaunchTime"))
    if elapsed is None or elapsed <= timeout:
        return
    if reason != REASON_BLUE_GREEN:
        await _drop_failed_replacement(
            status, patch, client, ref, state, reason, f"not ready within {timeout}s", logger
        )
        return
    new_id, old_id = state.id, status.get("instanceId")
    logger.warning(
        "Blue-green replacement %s not ready after %.0fs; aborting, keeping %s",
        new_id, elapsed, old_id,
    )
    await _destroy_or_retry(client, new_id)
    await _remember_replacement(status, ref, state, f"not ready within {timeout}s")
    patch.status["blueGreenFailedTemplate"] = _replacement_marker(status)
    patch.status["message"] = (
        f"Blue-green update aborted: replacement {new_id} not healthy "
        f"within {timeout}s; still serving {old_id}"
    )
    _clear_rollover(patch)


def _promote_replacement(
    status: dict[str, Any],
    patch: kopf.Patch,
    state: InstanceState,
    reason: str,
    *,
    external: int | None,
    healthy: bool,
) -> None:
    """Make the replacement the serving rental in status."""
    patch.status["instanceId"] = state.id
    patch.status["offerId"] = status.get("rolloverOfferId")
    patch.status["hostId"] = status.get("rolloverHostId")
    patch.status["machineId"] = status.get("rolloverMachineId")
    patch.status["resolvedTemplate"] = status.get("rolloverResolvedTemplate")
    patch.status["resolvedTemplateHash"] = status.get("rolloverResolvedTemplateHash")
    patch.status["templateBinding"] = status.get("rolloverTemplateBinding")
    patch.status["launchRequest"] = status.get("rolloverLaunchRequest")
    patch.status["launchRevision"] = status.get("rolloverLaunchRevision")
    patch.status["replacementFailedOffers"] = []
    patch.status["resolvedOrder"] = status.get("rolloverResolvedOrder")
    patch.status["lastLaunchTime"] = status.get("rolloverLaunchTime")
    patch.status["phase"] = _phase_from_status(state.status)
    patch.status["publicIp"] = state.public_ip
    patch.status["sshPort"] = state.ssh_port
    patch.status["actualCostPerHour"] = state.dph_total
    patch.status["workerHealthy"] = True if healthy else None
    patch.status["healthFailureCount"] = 0
    patch.status["healthExternalPort"] = external
    patch.status["launchTimedOut"] = None
    if reason == REASON_BLUE_GREEN:
        patch.status["message"] = f"Blue-green update complete: now serving instance {state.id}"
        patch.status["blueGreenFailedTemplate"] = None
    else:
        patch.status["message"] = f"Rolled over to instance {state.id} before rental expiry"
    _clear_rollover(patch)


def _rollover_reason(spec: dict[str, Any], status: dict[str, Any]) -> str:
    """Why the in-flight replacement exists.

    ``status.rolloverReason`` is absent when a pre-0.4 CRD schema pruned it
    (controller or chart rollback while a blue-green was in flight). Treating
    that as an expiry rollover would drop the blue-green timeout and keep two
    paid rentals forever, so infer it: a replacement built from a different
    template or order than the serving one, under a BlueGreen strategy, is
    blue-green.
    """
    stored = status.get("rolloverReason")
    if stored:
        return str(stored)
    if not UpdateStrategy.from_spec(spec).blue_green:
        return REASON_EXPIRY
    for field in ("ResolvedTemplate", "ResolvedOrder"):
        built_from = status.get(f"rollover{field}")
        serving = status.get(field[0].lower() + field[1:])
        if built_from and serving and _base_marker(built_from) != _base_marker(serving):
            return REASON_BLUE_GREEN
    return REASON_EXPIRY


def _base_marker(marker: str) -> str:
    """Drop the picked-offer suffix: 'order@5#999' and 'order@5#123' are one order."""
    return marker.split("#", 1)[0]


def _clear_rollover(patch: kopf.Patch) -> None:
    patch.status["rolloverInstanceId"] = None
    patch.status["rolloverOfferId"] = None
    patch.status["rolloverHostId"] = None
    patch.status["rolloverMachineId"] = None
    patch.status["rolloverLaunchTime"] = None
    patch.status["rolloverCostPerHour"] = None
    patch.status["rolloverResolvedTemplate"] = None
    patch.status["rolloverResolvedTemplateHash"] = None
    patch.status["rolloverTemplateBinding"] = None
    patch.status["rolloverLaunchRequest"] = None
    patch.status["rolloverLaunchRevision"] = None
    patch.status["rolloverResolvedOrder"] = None
    patch.status["rolloverReason"] = None
    patch.status["rolloverRequireHealthy"] = None


@kopf.timer(GROUP, VERSION, PLURAL, interval=CONFIG.health_probe_seconds, idle=10)
async def probe_health(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    uid: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """Dedicated worker health prober.

    Runs at CONFIG.health_probe_seconds (default 24s → 5 probes per 2 min);
    spec.healthCheck.intervalSeconds can only throttle further. Reads
    publicIp/phase/healthExternalPort mirrored into status by sync_status, so
    a probe costs one HTTP GET to the worker and zero Vast.ai API calls.
    """
    hc = HealthCheckConfig.from_spec(spec)
    if hc is None or not (status.get("instanceId") or status.get("observedInstanceId")):
        return
    await _probe_worker(hc, status, patch, Ref(namespace, name, uid), logger)


async def _probe_worker(
    hc: HealthCheckConfig,
    status: dict[str, Any],
    patch: kopf.Patch,
    ref: Ref,
    logger: logging.Logger,
) -> None:
    """Probe the worker's health endpoint and settle the verdict.

    workerHealthy transitions: None (not yet probed / in initial delay) →
    True on the first 2xx → False only after failureThreshold consecutive
    failures, so a single network blip doesn't fire an alert.
    """
    public_ip = status.get("publicIp")
    if status.get("phase") != "Running" or not public_ip:
        return

    now = dt.datetime.now(dt.UTC)

    if hc.initial_delay_seconds > 0:
        since_launch = seconds_since(status.get("lastLaunchTime"))
        if since_launch is not None and since_launch < hc.initial_delay_seconds:
            return

    # Per-instance throttle: the kopf timer is the floor, spec only slows.
    since_probe = seconds_since(status.get("lastHealthProbeTime"))
    if since_probe is not None and since_probe < hc.interval_seconds - 1:
        return

    external = int(status.get("healthExternalPort") or hc.port)
    url = hc.url(str(public_ip), external)
    probed = status.get("instanceId")
    healthy, detail = await probe(url, timeout_seconds=hc.timeout_seconds)
    if status.get("instanceId") != probed:
        return  # kopf's status is live: the worker was replaced meanwhile

    patch.status["lastHealthProbeTime"] = now.isoformat()
    if healthy:
        patch.status["workerHealthy"] = True
        patch.status["healthFailureCount"] = 0
        patch.status["workerHealthMessage"] = detail
        _note_events(status, patch, ref)
        return

    failures = int(status.get("healthFailureCount") or 0) + 1
    patch.status["healthFailureCount"] = failures
    patch.status["workerHealthMessage"] = detail
    if failures >= hc.failure_threshold:
        patch.status["workerHealthy"] = False
        logger.warning(
            "Worker unhealthy on %s (%d consecutive failures): %s", url, failures, detail
        )
        _note_events(status, patch, ref)

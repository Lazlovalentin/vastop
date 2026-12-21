"""Handlers for VastInstance — resolve Template+Order then launch a Vast.ai instance."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any

import kopf

from .. import surge
from ..config import CONFIG
from ..health import HealthCheckConfig, probe
from ..launcher import LaunchError, LaunchResult, launch_instance, was_launched
from ..resolver import fetch_template, resolve_api_key
from ..timeutils import seconds_since
from ..vast_client import InstanceState, VastAPIError, VastClient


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


@dataclass(frozen=True)
class Replacement:
    """Why a second rental is launched next to the serving one."""

    reason: str
    require_healthy: bool
    message: str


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


def _client_for(spec: dict[str, Any], namespace: str) -> VastClient:
    return VastClient(api_key=resolve_api_key(spec, namespace))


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
    patch: kopf.Patch,
    namespace: str,
    logger: logging.Logger,
    *,
    name: str,
    avoid_offers: set[int] | frozenset[int] = frozenset(),
) -> LaunchResult:
    patch.status["phase"] = "Resolving"
    # In a group, stay off the offers and hosts the sibling replicas hold.
    sibling_offers, sibling_hosts = surge.sibling_occupancy(spec, namespace, name)
    try:
        result = await launch_instance(
            spec, namespace, exclude_offers=sibling_offers, avoid_offers=avoid_offers,
            exclude_hosts=sibling_hosts,
        )
    except LaunchError as exc:
        raise kopf.TemporaryError(str(exc), delay=60) from exc

    patch.status["instanceId"] = result.instance_id
    patch.status["offerId"] = result.offer_id
    patch.status["hostId"] = result.order.host_id
    patch.status["machineId"] = result.order.machine_id
    patch.status["resolvedTemplate"] = result.template.resolved_marker
    patch.status["resolvedTemplateHash"] = result.template.template_hash_id
    patch.status["resolvedOrder"] = result.order.resolved_marker
    patch.status["phase"] = "Creating"
    patch.status["message"] = f"Provisioning from offer {result.offer_id}"
    patch.status["lastLaunchTime"] = dt.datetime.now(dt.UTC).isoformat()
    # New rental, new worker: forget previous health observations.
    patch.status["workerHealthy"] = None
    patch.status["healthFailureCount"] = 0
    patch.status["healthExternalPort"] = None
    logger.info("VastInstance launched: %s", result.instance_id)
    return result


@kopf.on.create(GROUP, VERSION, PLURAL)
async def on_create(
    spec: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    logger: logging.Logger,
    name: str = "",
    **_: Any,
) -> dict[str, Any]:
    result = await _launch_and_patch(spec, patch, namespace, logger, name=name)
    return {"offerId": result.offer_id, "instanceId": result.instance_id}


@kopf.on.update(GROUP, VERSION, PLURAL)
async def on_update(
    spec: dict[str, Any],
    status: dict[str, Any],
    diff: kopf.Diff,
    patch: kopf.Patch,
    namespace: str,
    logger: logging.Logger,
    name: str = "",
    **_: Any,
) -> None:
    instance_id = status.get("instanceId")
    if not instance_id:
        return

    watched = {
        ("spec", "templateRef", "name"),
        ("spec", "orderRef", "name"),
    }
    changed = {tuple(d.field) for d in diff if d.field}
    if not changed.intersection(watched):
        return

    if not spec.get("recreateOnRefChange", True):
        logger.warning("Refs changed but recreateOnRefChange=false; ignoring")
        return

    client = _client_for(spec, namespace)
    strategy = UpdateStrategy.from_spec(spec)
    if strategy.blue_green:
        # A replacement already in flight was built from the old refs.
        stale = status.get("rolloverInstanceId")
        if stale:
            await _destroy_quietly(client, int(stale), logger)
            _clear_rollover(patch)
        logger.info("Refs changed (%s); blue-green replacing instance %s", changed, instance_id)
        granted = await _gated_replacement(
            spec, status, patch, namespace, name,
            Replacement(REASON_BLUE_GREEN, strategy.require_healthy,
                        "Blue-green update after ref change"),
        )
        if not granted:
            # Nothing was rented; kopf replays this diff after the delay.
            raise kopf.TemporaryError("waiting for a surge slot", delay=30)
        return

    logger.info("Refs changed (%s); destroying instance %s and recreating", changed, instance_id)
    await client.destroy_instance(int(instance_id))
    patch.status["instanceId"] = None
    patch.status["phase"] = "Resolving"
    patch.status["message"] = "Recreating after ref change"
    try:
        await _launch_and_patch(spec, patch, namespace, logger, name=name)
    except kopf.TemporaryError as exc:
        # The old rental is already destroyed. Raising would make kopf replay
        # this same diff later, by which time the sync timer has relaunched --
        # and the replay would destroy that fresh rental. Hand over instead:
        # instanceId is cleared, so sync_status owns the relaunch from here.
        logger.warning("Launch after ref change failed (%s); sync will relaunch", exc)


@kopf.on.delete(GROUP, VERSION, PLURAL)
async def on_delete(
    spec: dict[str, Any],
    status: dict[str, Any],
    namespace: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    instance_id = status.get("instanceId")
    rollover_id = status.get("rolloverInstanceId")
    if not instance_id and not rollover_id:
        logger.info("No instanceId in status; nothing to destroy")
        return
    client = _client_for(spec, namespace)
    if instance_id:
        await client.destroy_instance(int(instance_id))
        logger.info("Destroyed Vast.ai instance %s", instance_id)
    if rollover_id:
        # A rollover was in flight: the replacement rental must die too.
        await client.destroy_instance(int(rollover_id))
        logger.info("Destroyed in-flight rollover instance %s", rollover_id)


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
    if not name:
        return False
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
    if not name or not launched_hash:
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
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    logger: logging.Logger,
    name: str = "",
    **_: Any,
) -> None:
    instance_id = status.get("instanceId")
    if not instance_id:
        await _relaunch_if_pending(spec, status, patch, namespace, logger, name)
        return

    if status.get("replacementWait"):
        patch.status["replacementWait"] = None  # set again below if still waiting
    strategy = UpdateStrategy.from_spec(spec)
    replacement_started = False
    in_flight = bool(status.get("rolloverInstanceId"))
    drift = not in_flight and _check_template_drift(spec, status, namespace)
    if not in_flight and not drift:
        _adopt_unchanged_template(spec, status, patch, namespace)
    if strategy.blue_green and drift:
        marker = _live_template_marker(spec, namespace)
        if marker and marker == status.get("blueGreenFailedTemplate"):
            # This template version already failed its blue-green gate;
            # don't relaunch every sync. A new template version retries.
            pass
        else:
            try:
                replacement_started = await _gated_replacement(
                    spec, status, patch, namespace, name,
                    Replacement(REASON_BLUE_GREEN, strategy.require_healthy,
                                "Blue-green update after VastTemplate change"),
                )
            except kopf.TemporaryError as exc:
                # Keep mirroring the serving rental; the next tick retries.
                logger.warning("Blue-green replacement not launched: %s", exc)
                patch.status["replacementWait"] = f"Replacement launch failed: {exc}"
            if replacement_started:
                logger.info(
                    "VastTemplate drift detected (was %s); blue-green replacing instance %s",
                    status.get("resolvedTemplate"), instance_id,
                )
    elif not strategy.blue_green and drift:
        logger.info(
            "VastTemplate drift detected (was %s); destroying instance %s and recreating",
            status.get("resolvedTemplate"),
            instance_id,
        )
        client = _client_for(spec, namespace)
        try:
            await client.destroy_instance(int(instance_id))
        except VastAPIError as exc:
            # An already-gone rental is not an error (destroy swallows 404), so
            # this one may still be running: launching now would pay for two.
            raise kopf.TemporaryError(
                f"Destroy failed during template-drift recreate: {exc}", delay=60
            ) from exc
        patch.status["instanceId"] = None
        patch.status["phase"] = "Resolving"
        patch.status["message"] = "Recreating after VastTemplate update"
        await _launch_and_patch(spec, patch, namespace, logger, name=name)
        return

    client = _client_for(spec, namespace)
    state: InstanceState | None = await client.get_instance(int(instance_id))
    restart = RestartConfig.from_spec(spec)
    if state is None and in_flight:
        # The serving rental is gone (expired, reclaimed) while a replacement
        # is on its way: promote the replacement instead of restarting.
        await _finish_rollover(spec, status, patch, RolloverConfig.from_spec(spec), client, logger)
        return
    if state is None:
        _set_phase(status, patch, "Failed")
        patch.status["message"] = f"Instance {instance_id} not found on Vast.ai"
        if restart.enabled:
            await _restart(
                spec, status, patch, restart, namespace, logger,
                reason="rental not found on Vast.ai", name=name,
            )
        return

    start_failure = state.start_failure
    phase = "Failed" if start_failure else _phase_from_status(state.status)
    _set_phase(status, patch, phase)
    patch.status["publicIp"] = state.public_ip
    patch.status["sshPort"] = state.ssh_port
    patch.status["actualCostPerHour"] = state.dph_total
    patch.status["message"] = (
        f"Container failed to start: {start_failure}"
        if start_failure
        else f"Vast status: {state.status}"
    )
    patch.status["rentalEndTime"] = (
        dt.datetime.fromtimestamp(state.end_date, tz=dt.UTC).isoformat()
        if state.end_date
        else None
    )

    # Persist the external port for the health prober: the dedicated
    # probe_health timer runs much more often than this sync and must not
    # burn a Vast.ai API call per probe just to learn the port mapping.
    hc = HealthCheckConfig.from_spec(spec)
    if hc is not None:
        external = state.external_port(hc.port)
        if external is not None:
            patch.status["healthExternalPort"] = external

    # An in-flight rollover already has a replacement on the way; let it finish
    # rather than destroying the rental it is about to take over from.
    if restart.enabled and not in_flight and not replacement_started:
        reason = _restart_reason(restart, phase, status)
        if reason is not None:
            await _restart(
                spec, status, patch, restart, namespace, logger,
                reason=reason, client=client, destroy_id=int(instance_id), name=name,
            )
            return

    if replacement_started:
        return  # green launched this tick; promotion is checked next sync
    await _maybe_rollover(spec, status, patch, state, client, namespace, logger, name)


def _set_phase(status: dict[str, Any], patch: kopf.Patch, phase: str) -> None:
    """Write the phase, stamping phaseTransitionTime only when it changes."""
    patch.status["phase"] = phase
    if status.get("phase") != phase or not status.get("phaseTransitionTime"):
        patch.status["phaseTransitionTime"] = dt.datetime.now(dt.UTC).isoformat()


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
    namespace: str,
    logger: logging.Logger,
    *,
    reason: str,
    client: VastClient | None = None,
    destroy_id: int | None = None,
    name: str = "",
) -> None:
    """Replace the rental: destroy the old one if it still exists, launch anew."""
    since_launch = seconds_since(status.get("lastLaunchTime"))
    if since_launch is not None and since_launch < restart.min_interval_seconds:
        wait = int(restart.min_interval_seconds - since_launch)
        patch.status["message"] = f"Restart pending ({reason}); backing off {wait}s"
        return

    logger.warning("Restarting VastInstance: %s", reason)
    if client is not None and destroy_id is not None:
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
    # The machine that just failed us is not a good place for the next rental.
    await _launch_and_patch(
        spec, patch, namespace, logger, name=name, avoid_offers=_rented_offers(status)
    )


async def _relaunch_if_pending(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    logger: logging.Logger,
    name: str,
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
            _client_for(spec, namespace), logger,
        )
        return

    logger.info("VastInstance has no rental after a failed replacement; relaunching")
    await _launch_and_patch(spec, patch, namespace, logger, name=name)


def _live_template_marker(spec: dict[str, Any], namespace: str) -> str | None:
    name = (spec.get("templateRef") or {}).get("name")
    if not name:
        return None
    try:
        return fetch_template(namespace, name).resolved_marker
    except kopf.TemporaryError:
        return None


async def _destroy_quietly(client: VastClient, instance_id: int, logger: logging.Logger) -> None:
    try:
        await client.destroy_instance(instance_id)
    except VastAPIError as exc:
        logger.warning("Destroy of instance %s failed: %s", instance_id, exc)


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
    namespace: str,
    plan: Replacement,
    name: str = "",
) -> None:
    """Launch a replacement rental next to the current one (rollover slot)."""
    try:
        sibling_offers, sibling_hosts = surge.sibling_occupancy(spec, namespace, name)
        result = await launch_instance(
            spec, namespace,
            exclude_offers=_rented_offers(status) | sibling_offers
            | {int(o) for o in status.get("replacementFailedOffers") or []},
            exclude_hosts=sibling_hosts,
        )
    except LaunchError as exc:
        raise kopf.TemporaryError(f"Replacement launch failed: {exc}", delay=60) from exc

    patch.status["rolloverInstanceId"] = result.instance_id
    patch.status["rolloverOfferId"] = result.offer_id
    patch.status["rolloverHostId"] = result.order.host_id
    patch.status["rolloverMachineId"] = result.order.machine_id
    patch.status["rolloverLaunchTime"] = dt.datetime.now(dt.UTC).isoformat()
    patch.status["rolloverResolvedTemplate"] = result.template.resolved_marker
    patch.status["rolloverResolvedOrder"] = result.order.resolved_marker
    patch.status["rolloverResolvedTemplateHash"] = result.template.template_hash_id
    patch.status["rolloverReason"] = plan.reason
    patch.status["rolloverRequireHealthy"] = plan.require_healthy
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
    namespace: str,
    logger: logging.Logger,
    name: str = "",
) -> None:
    cfg = RolloverConfig.from_spec(spec)

    # Finish any in-flight replacement — a blue-green one runs even when
    # pre-expiry rollover is disabled.
    if status.get("rolloverInstanceId"):
        await _finish_rollover(spec, status, patch, cfg, client, logger)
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
    await _gated_replacement(
        spec, status, patch, namespace, name,
        Replacement(REASON_EXPIRY, cfg.require_healthy, "Rollover in progress"),
    )


async def _gated_replacement(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    plan: Replacement,
) -> bool:
    """_start_replacement behind the group's maxSurge. False = deferred."""
    granted, why = surge.acquire(spec, namespace, name)
    if not granted:
        _log.info("%s/%s replacement deferred: %s", namespace, name, why)
        # Not status.message: the live-state mirror rewrites that every tick.
        patch.status["replacementWait"] = f"{plan.message} deferred: {why}"
        return False
    patch.status["replacementWait"] = None
    try:
        await _start_replacement(spec, status, patch, namespace, plan, name)
    except BaseException:
        surge.release(spec, namespace, name)
        raise
    return True


# A replacement whose host cannot start the container is retried elsewhere
# this many times before the update is given up.
MAX_REPLACEMENT_START_FAILURES = 3


async def _drop_failed_replacement(
    status: dict[str, Any],
    patch: kopf.Patch,
    client: VastClient,
    new_id: int,
    reason: str,
    failure: str,
    logger: logging.Logger,
) -> None:
    """Destroy a replacement that will never start; the next tick tries another offer."""
    await _destroy_quietly(client, new_id, logger)
    failed = [int(o) for o in status.get("replacementFailedOffers") or []]
    if status.get("rolloverOfferId") is not None:
        failed.append(int(status["rolloverOfferId"]))
    failed = failed[-MAX_REPLACEMENT_START_FAILURES:]
    logger.warning("Replacement %s failed to start (%s); dropping it", new_id, failure)
    _clear_rollover(patch)
    if len(failed) >= MAX_REPLACEMENT_START_FAILURES and reason == REASON_BLUE_GREEN:
        patch.status["blueGreenFailedTemplate"] = status.get("rolloverResolvedTemplate")
        patch.status["replacementFailedOffers"] = []
        patch.status["message"] = (
            f"Blue-green update aborted: {len(failed)} replacements failed to start"
        )
        return
    patch.status["replacementFailedOffers"] = failed
    patch.status["message"] = f"Replacement {new_id} failed to start ({failure}); retrying"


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
    logger: logging.Logger,
) -> None:
    """Promote the replacement once it's ready; destroy the old rental.

    The old rental is kept alive until the replacement reports healthy —
    unless the old one already expired, in which case the replacement is
    promoted as-is (better a booting worker than none). A blue-green
    replacement that misses updateStrategy.timeoutSeconds is destroyed and
    the old rental keeps serving.
    """
    new_id = int(status["rolloverInstanceId"])
    reason = _rollover_reason(spec, status)
    new_state = await client.get_instance(new_id)
    if new_state is None:
        logger.warning("Rollover replacement %s disappeared; will relaunch", new_id)
        _clear_rollover(patch)
        return
    if new_state.start_failure:
        await _drop_failed_replacement(status, patch, client, new_id, reason,
                                       new_state.start_failure, logger)
        return

    stored = status.get("rolloverRequireHealthy")
    if stored is not None:
        require_healthy = bool(stored)
    else:
        require_healthy = cfg.require_healthy if cfg is not None else True
    hc = HealthCheckConfig.from_spec(spec)
    health_gated = require_healthy and hc is not None
    ready, new_external = await _replacement_ready(
        new_state, hc, require_healthy, new_id, logger
    )

    raw_old_id = status.get("instanceId")
    old_id = int(raw_old_id) if raw_old_id else None
    old_state = await client.get_instance(old_id) if old_id is not None else None

    if not ready and old_state is not None:
        if reason == REASON_BLUE_GREEN:
            timeout = UpdateStrategy.from_spec(spec).timeout_seconds
            elapsed = seconds_since(status.get("rolloverLaunchTime"))
            if elapsed is not None and elapsed > timeout:
                logger.warning(
                    "Blue-green replacement %s not ready after %.0fs; aborting, keeping %s",
                    new_id, elapsed, old_id,
                )
                await _destroy_quietly(client, new_id, logger)
                patch.status["blueGreenFailedTemplate"] = status.get(
                    "rolloverResolvedTemplate"
                )
                patch.status["message"] = (
                    f"Blue-green update aborted: replacement {new_id} not healthy "
                    f"within {timeout}s; still serving {old_id}"
                )
                _clear_rollover(patch)
        return  # old still alive; keep waiting for the replacement

    if old_state is not None and old_id is not None:
        await client.destroy_instance(old_id)
        logger.info("Rollover complete: destroyed old rental %s", old_id)
    else:
        logger.warning(
            "Old rental %s already gone; promoting replacement %s immediately",
            old_id, new_id,
        )

    patch.status["instanceId"] = new_id
    patch.status["offerId"] = status.get("rolloverOfferId")
    patch.status["hostId"] = status.get("rolloverHostId")
    patch.status["machineId"] = status.get("rolloverMachineId")
    patch.status["resolvedTemplate"] = status.get("rolloverResolvedTemplate")
    patch.status["resolvedTemplateHash"] = status.get("rolloverResolvedTemplateHash")
    patch.status["replacementFailedOffers"] = []
    patch.status["resolvedOrder"] = status.get("rolloverResolvedOrder")
    patch.status["lastLaunchTime"] = status.get("rolloverLaunchTime")
    patch.status["phase"] = _phase_from_status(new_state.status)
    patch.status["publicIp"] = new_state.public_ip
    patch.status["sshPort"] = new_state.ssh_port
    patch.status["workerHealthy"] = True if ready and health_gated else None
    patch.status["healthFailureCount"] = 0
    patch.status["healthExternalPort"] = new_external
    if reason == REASON_BLUE_GREEN:
        patch.status["message"] = f"Blue-green update complete: now serving instance {new_id}"
        patch.status["blueGreenFailedTemplate"] = None
    else:
        patch.status["message"] = f"Rolled over to instance {new_id} before rental expiry"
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
    patch.status["rolloverResolvedTemplate"] = None
    patch.status["rolloverResolvedTemplateHash"] = None
    patch.status["rolloverResolvedOrder"] = None
    patch.status["rolloverReason"] = None
    patch.status["rolloverRequireHealthy"] = None


@kopf.timer(GROUP, VERSION, PLURAL, interval=CONFIG.health_probe_seconds, idle=10)
async def probe_health(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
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
    if hc is None or not status.get("instanceId"):
        return
    await _probe_worker(hc, status, patch, logger)


async def _probe_worker(
    hc: HealthCheckConfig,
    status: dict[str, Any],
    patch: kopf.Patch,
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
    healthy, detail = await probe(url, timeout_seconds=hc.timeout_seconds)

    patch.status["lastHealthProbeTime"] = now.isoformat()
    if healthy:
        patch.status["workerHealthy"] = True
        patch.status["healthFailureCount"] = 0
        patch.status["workerHealthMessage"] = detail
        return

    failures = int(status.get("healthFailureCount") or 0) + 1
    patch.status["healthFailureCount"] = failures
    patch.status["workerHealthMessage"] = detail
    if failures >= hc.failure_threshold:
        patch.status["workerHealthy"] = False
        logger.warning(
            "Worker unhealthy on %s (%d consecutive failures): %s", url, failures, detail
        )

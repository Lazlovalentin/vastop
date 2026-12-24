"""Shared launch logic used by both the VastInstance handler and VastAlert recreate.

Keep this module free of kopf-specific objects (Patch, Diff, etc.) so it can
be invoked from any controller.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import kopf

from . import enrollment, releases, spend, surge
from .leadership import NotSentError
from .operations import Journal, rental_record
from .resolver import (
    DiskTooSmall,
    OrderPick,
    TemplateSpec,
    fetch_order_candidates,
    fetch_template,
    is_versioned,
    resolve_api_key,
)
from .template_policy import override_findings
from .vast_client import VastAPIError, VastClient

logger = logging.getLogger(__name__)

# Offers tried per launch when the API refuses one (taken, host gone). Each
# refusal is a 4xx, so nothing is rented; the bound only caps API calls.
MAX_OFFER_ATTEMPTS = 3


@dataclass(frozen=True)
class LaunchResult:
    instance_id: int
    offer_id: int
    template: TemplateSpec
    order: OrderPick


class LaunchError(RuntimeError):
    """Raised when launching a Vast.ai instance from a VastInstance spec fails."""


def was_launched(status: dict[str, Any]) -> bool:
    """True once a rental has been launched for this VastInstance at least once.

    Tells "no instanceId because the first launch is still being retried by
    on_create" apart from "no instanceId because a replacement launch failed
    after the old rental was destroyed". Only the second is the sync timer's to
    relaunch; acting on the first would race on_create into a double rental.
    resolvedTemplate covers instances launched before lastLaunchTime existed.
    """
    return bool(status.get("lastLaunchTime") or status.get("resolvedTemplate"))


def _merge_env(template: TemplateSpec, spec: dict[str, Any]) -> dict[str, str]:
    merged = dict(template.env)
    merged.update(dict(spec.get("envOverrides") or {}))
    return merged


async def check_budget(
    client: VastClient,
    spec: dict[str, Any],
    journal: Journal,
    *,
    where: dict[str, set[Any]] | None = None,
    machine_failed: bool = False,
    template: TemplateSpec | None = None,
) -> list[OrderPick] | None:
    """Before a rental is destroyed to replace it: would the new one fit?

    Returns the offers that do, for :func:`launch_instance`, and holds the room
    for them. None without a limit; then only offers with too small a disk for the
    template keep the rental. ``where`` has the offers and machines the
    launch will keep off. By default the offer of the old rental comes last: a
    group pins it, and it has usually left the Order.

    ``machine_failed`` puts every offer on the machine of the old rental last:
    the Order remembers it only after the destroy, too late for this list.
    ``template`` is needed for a versioned reference; its disk is part of the price.
    """
    budget = await spend.open_budget(client, spec, journal)
    ref, order_ref, seen = journal.ref, spec["orderRef"], journal.seen
    if where is None:
        offers, hosts = surge.sibling_occupancy(spec, ref.namespace, ref.name)
        old_offer = seen.get("offerId")
        where = {"exclude_offers": offers, "exclude_hosts": hosts,
                 "avoid_offers": set() if old_offer is None else {int(old_offer)}}
    try:
        template = template or fetch_template(ref.namespace, spec["templateRef"]["name"])
        candidates = fetch_order_candidates(
            ref.namespace, order_ref["name"], offer_id=order_ref.get("offerId"),
            exclude=where["exclude_offers"], avoid=where["avoid_offers"],
            exclude_hosts=where["exclude_hosts"], min_disk_gb=template.disk_gb,
        )
    except kopf.TemporaryError as exc:
        if not budget.limits and not isinstance(exc, DiskTooSmall):
            return None
        # Nothing to launch from, so nothing is given up for it either.
        raise spend.LaunchHeld(f"keeping the rental: {exc}", delay=60) from exc
    if not budget.limits:
        return None
    failed = seen.get("machineId") if machine_failed else None
    if failed is not None:
        candidates.sort(key=lambda pick: pick.machine_id == int(failed))
    fitting = [pick for pick in candidates if budget.fits(pick, template.disk_gb)][:MAX_OFFER_ATTEMPTS]
    if not fitting and budget.refusal:
        raise budget.refusal
    budget.reserve(fitting, template.disk_gb)
    return fitting


async def launch_instance(
    spec: dict[str, Any],
    namespace: str,
    *,
    journal: Journal,
    exclude_offers: set[int] | frozenset[int] = frozenset(),
    avoid_offers: set[int] | frozenset[int] = frozenset(),
    exclude_hosts: set[tuple[str, int]] | frozenset[tuple[str, int]] = frozenset(),
    template: TemplateSpec | None = None,
    offers: list[OrderPick] | None = None,
) -> LaunchResult:
    """Resolve refs, pick the cheapest usable offer, create the Vast.ai instance.

    ``exclude_offers`` are offers this VastInstance already rents (a
    replacement runs next to the serving rental); ``avoid_offers`` are tried
    last (the machine a restart is moving away from). When Vast.ai refuses an
    offer with a 4xx -- it was taken since the Order's last search -- the next
    cheapest is tried, up to MAX_OFFER_ATTEMPTS. Any other failure stops at
    once: after a 5xx or a timeout the rental may exist, and trying another
    offer could pay for two.

    An offer that does not fit a spend limit is skipped without asking
    Vast.ai and does not count as an attempt: offers are ranked by placement
    first, so a later one can be cheaper.

    ``template`` is what :func:`releases.prepare` confirmed a moment ago,
    ``offers`` what :func:`check_budget` did.

    ``journal`` stores the intent before each create, so a launch whose
    result got lost is found again instead of being repeated.

    Caller is responsible for writing the returned IDs onto the owning
    VastInstance status (via kopf patch or CustomObjectsApi).
    """
    order_ref = spec["orderRef"]
    if spec.get("onstartOverride") is not None and not is_versioned(spec):
        raise LaunchError("onstartOverride needs templateRef.version")
    if template is None and not is_versioned(spec):
        template = fetch_template(namespace, spec["templateRef"]["name"])
    client = VastClient(api_key=resolve_api_key(spec, namespace), owner_uid=journal.ref.uid)
    if template is None:
        template = await releases.resolve(client, spec, journal)
    refused = override_findings(dict(spec.get("envOverrides") or {}), template.policy)
    if refused:
        if template.policy.enforce:
            raise LaunchError("; ".join(refused))
        logger.warning("Launching despite template policy: %s", "; ".join(refused))
    # offerId pins a specific offer (VastInstanceGroup spreads replicas across
    # distinct offers); absent → cheapest first.
    candidates = offers or fetch_order_candidates(
        namespace, order_ref["name"], offer_id=order_ref.get("offerId"),
        exclude=set(exclude_offers), avoid=set(avoid_offers), exclude_hosts=set(exclude_hosts),
        min_disk_gb=template.disk_gb,
    )

    await journal.open(client)
    budget = await spend.open_budget(client, spec, journal)
    refusals: list[str] = []
    for pick in candidates:
        if len(refusals) == MAX_OFFER_ATTEMPTS:
            break
        if not budget.claim(pick, template.disk_gb):
            continue
        label = await journal.begin(
            rental_record(template, pick), spend.offer_price(pick, template.disk_gb)
        )
        budget.sending(label)
        try:
            injected = await _launch_env(template, journal, label)
            instance_id = await _create(client, template, spec, pick, label, injected)
        except (NotSentError, enrollment.EnrollmentError):
            budget.not_rented()
            await journal.not_sent()
            raise
        except VastAPIError as exc:
            if not exc.rejected:
                raise LaunchError(f"Vast.ai create failed: {exc}") from exc
            budget.not_rented()
            await journal.rejected()
            if template.enroll:
                await enrollment.discard(label.rsplit("/", 1)[-1])
            logger.warning("Offer %s refused (%s); trying the next one", pick.offer_id, exc)
            refusals.append(f"offer {pick.offer_id}: {exc}")
            continue
        budget.confirmed()
        logger.info(
            "Launched VastInstance ns=%s template=%s order=%s offer=%s id=%s",
            namespace,
            template.resolved_marker,
            pick.resolved_marker,
            pick.offer_id,
            instance_id,
        )
        return LaunchResult(
            instance_id=instance_id,
            offer_id=pick.offer_id,
            template=template,
            order=pick,
        )
    if budget.refusal:
        if not refusals:
            raise budget.refusal
        refusals.append(str(budget.refusal))
    raise LaunchError("Vast.ai create failed: " + "; ".join(refusals))


async def _launch_env(template: TemplateSpec, journal: Journal, label: str) -> dict[str, str]:
    """Env the operator sets itself (manifests cannot use the prefix), new for
    every rental and therefore not part of the launch revision."""
    if not template.binding:
        return {}
    launch_id = label.rsplit("/", 1)[-1]
    env = {"VASTOP_LAUNCH_ID": launch_id}
    if template.enroll:
        env |= await enrollment.register(journal.ref, launch_id, journal.generation, template)
    return env


async def _create(
    client: VastClient, template: TemplateSpec, spec: dict[str, Any], pick: OrderPick,
    label: str, injected: dict[str, str],
) -> int:
    env = _merge_env(template, spec) | injected
    return await client.create_instance(
        offer_id=pick.offer_id,
        label=label,
        # Always send the image/onstart even when launching by template
        # hash: the SDK serializes missing values as JSON null, and the
        # Vast.ai backend takes the payload over the template, so a null
        # image produces a broken docker reference on the host.
        image=template.image,
        disk_gb=template.disk_gb,
        env=env,
        onstart=template.onstart,
        ssh_key=template.ssh_key,
        runtype=template.runtype,
        template_hash_id=template.template_hash_id,
        bid_price_per_hour=(
            pick.bid_price_per_hour if pick.rental_type == "interruptible" else None
        ),
    )

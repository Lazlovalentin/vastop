"""Cross-resource lookup helpers used by handlers.

VastInstance points at a VastTemplate (config) and a VastOrder (offer list) via
``templateRef`` / ``orderRef``. This module fetches those resources from the
API server and provides convenience accessors.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import kopf
from kubernetes import client as k8s_client

from . import failed_machines
from .config import CONFIG
from .placement import without_excluded
from .template_policy import TemplatePolicy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TemplateSpec:
    name: str
    generation: int
    image: str | None
    disk_gb: int
    env: dict[str, str]
    onstart: str | None
    ssh_key: str | None
    runtype: str = "ssh"
    template_hash_id: str | None = None
    template_phase: str | None = None
    policy: TemplatePolicy = field(default_factory=TemplatePolicy)
    # Set for a versioned template: what was found on Vast.ai (status shape).
    binding: dict[str, Any] | None = None
    # Digest of what the manifest asks for, and of what the rental then runs.
    launch_request: str | None = None
    launch_revision: str | None = None
    # The rental gets a one-time token for a worker certificate (enrollment.py).
    enroll: bool = False

    @property
    def resolved_marker(self) -> str:
        if self.binding:
            return release_marker(self.binding)
        return f"{self.name}@{self.generation}"

    @property
    def is_ready(self) -> bool:
        return self.template_phase == "Ready" and bool(self.template_hash_id)


@dataclass(frozen=True)
class OrderPick:
    name: str
    generation: int
    offer_id: int
    price_per_hour: float
    rental_type: str = "on-demand"
    bid_price_per_hour: float | None = None
    # Physical placement of the offer, from status.matchingOffers (None for
    # Orders written before placement existed).
    machine_id: int | None = None
    host_id: int | None = None
    storage_cost: float | None = None  # USD per GB and month

    @property
    def resolved_marker(self) -> str:
        return f"{self.name}@{self.generation}#{self.offer_id}"


class DiskTooSmall(kopf.TemporaryError):
    """The Order has offers, but none with the disk the template asks for."""


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def is_versioned(spec: Mapping[str, Any]) -> bool:
    """Whether templateRef names a release on Vast.ai instead of a VastTemplate."""
    return "version" in (spec.get("templateRef") or {})


def release_marker(ref: Mapping[str, Any]) -> str:
    """Marker of a versioned template; a VastTemplate's is ``name@generation``."""
    return f"{ref['name']}@v{ref['version']}"


def fetch_template(namespace: str, name: str) -> TemplateSpec:
    try:
        obj: dict[str, Any] = _custom().get_namespaced_custom_object(
            group=CONFIG.api_group,
            version=CONFIG.api_version,
            namespace=namespace,
            plural="vasttemplates",
            name=name,
        )
    except k8s_client.ApiException as exc:
        if exc.status == 404:
            raise kopf.TemporaryError(
                f"VastTemplate {namespace}/{name} not found", delay=30
            ) from exc
        raise kopf.TemporaryError(f"Error reading VastTemplate: {exc}", delay=30) from exc

    spec = obj.get("spec") or {}
    status = obj.get("status") or {}
    template_hash = status.get("vastTemplateHash")
    template_phase = status.get("phase")
    if not template_hash:
        raise kopf.TemporaryError(
            f"VastTemplate {namespace}/{name} not yet synced to Vast.ai (no hash)", delay=15
        )
    if template_phase != "Ready":
        raise kopf.TemporaryError(
            f"VastTemplate {namespace}/{name} phase={template_phase}, waiting for Ready", delay=15
        )
    synced = status.get("syncedGeneration")
    if synced is not None and int(synced) != _generation(obj):
        # The spec was edited and the template controller has not registered
        # it yet: the hash in status still belongs to the previous version.
        # Launching now would run the old template under the new marker.
        raise kopf.TemporaryError(
            f"VastTemplate {namespace}/{name} generation {_generation(obj)} not synced yet",
            delay=15,
        )
    return TemplateSpec(
        name=name,
        generation=_generation(obj),
        image=spec.get("image"),
        disk_gb=int(spec.get("diskGB", 32)),
        env=dict(spec.get("env") or {}),
        onstart=spec.get("onstart"),
        ssh_key=spec.get("sshKey"),
        runtype=spec.get("runtype", "ssh"),
        template_hash_id=template_hash,
        template_phase=template_phase,
        policy=TemplatePolicy.from_spec(spec),
    )


def _read_order(namespace: str, name: str) -> dict[str, Any]:
    try:
        obj: dict[str, Any] = _custom().get_namespaced_custom_object(
            group=CONFIG.api_group,
            version=CONFIG.api_version,
            namespace=namespace,
            plural="vastorders",
            name=name,
        )
    except k8s_client.ApiException as exc:
        if exc.status == 404:
            raise kopf.TemporaryError(
                f"VastOrder {namespace}/{name} not found", delay=30
            ) from exc
        raise kopf.TemporaryError(f"Error reading VastOrder: {exc}", delay=30) from exc
    return obj


def _published_offers(status: dict[str, Any]) -> list[dict[str, Any]]:
    published = [o for o in (status.get("matchingOffers") or []) if o.get("id") is not None]
    cheapest = status.get("cheapestOfferId")
    if published or not cheapest:
        return published
    # Status written before matchingOffers existed: only the cheapest is known.
    return [{"id": cheapest, "pricePerHour": status.get("cheapestPricePerHour")}]


def _pick(name: str, order: dict[str, Any], entry: dict[str, Any]) -> OrderPick:
    status = order.get("status") or {}
    bid = status.get("effectiveBidPerHour")
    return OrderPick(
        name=name,
        generation=_generation(order),
        offer_id=int(entry["id"]),
        price_per_hour=float(entry.get("pricePerHour") or 0.0),
        rental_type=status.get("rentalTypeInUse") or "on-demand",
        bid_price_per_hour=float(bid) if bid is not None else None,
        machine_id=_opt_int(entry.get("machineId")),
        host_id=_opt_int(entry.get("hostId")),
        storage_cost=entry.get("storageCostPerGBMonth"),
    )


def _has_disk(entry: dict[str, Any], min_disk_gb: float) -> bool:
    disk = entry.get("diskSpace")
    return disk is None or float(disk) >= min_disk_gb


def _find_offer(offers: list[dict[str, Any]], offer_id: int) -> dict[str, Any] | None:
    return next((o for o in offers if int(o["id"]) == offer_id), None)


def fetch_order_candidates(
    namespace: str,
    name: str,
    offer_id: int | None = None,
    exclude: set[int] | frozenset[int] = frozenset(),
    avoid: set[int] | frozenset[int] = frozenset(),
    exclude_hosts: set[tuple[str, int]] | frozenset[tuple[str, int]] = frozenset(),
    min_disk_gb: float = 0,
) -> list[OrderPick]:
    """Offers the referenced VastOrder currently knows about, best first.

    The Order publishes them ranked (preferred subdivision, then price); that
    order is kept.

    With ``offer_id`` (VastInstanceGroup pins one offer per replica) the list
    holds only that offer, which must still be in ``status.matchingOffers`` --
    otherwise it was taken and a TemporaryError lets the caller reassign.
    ``exclude`` drops offers this instance already rents: the Order status is
    refreshed on a timer, so it can still list the machine the serving rental
    took, and a replacement must not ask for it again. ``avoid`` only moves
    offers to the back (the machine that just failed is the last resort), and
    offers on a machine the Order remembers as failed go behind those.
    ``exclude_hosts`` drops offers on a machine/host a sibling replica uses,
    as ``("hostId", 7)`` / ``("machineId", 70)`` pairs.
    ``min_disk_gb`` is the disk of the template. Vast.ai rents a machine with less
    and cuts the disk without an error, so these offers are dropped, and
    DiskTooSmall is raised when no other is left. An unknown disk passes.

    A pin that is excluded or avoided is the offer this instance rents (a
    replacement) or just left (a restart): the whole pool is used instead, as
    it is when the pinned offer is on a machine remembered as failed or has too
    small a disk.
    """
    order = _read_order(namespace, name)
    published = order.get("status") or {}
    if published.get("rentalTypeInUse") == "interruptible" and not published.get(
        "effectiveBidPerHour"
    ):
        # Without a bid Vast.ai would rent on-demand, at the full price.
        raise kopf.TemporaryError(
            f"VastOrder {namespace}/{name} is interruptible but has no bid price", delay=60
        )
    offers = [
        o for o in without_excluded(_published_offers(published), order.get("spec") or {})
        if not _on_excluded_host(o, exclude_hosts)
    ]
    if offer_id is not None and int(offer_id) not in {*exclude, *avoid}:
        match = _find_offer(offers, int(offer_id))
        if match is None:
            raise kopf.TemporaryError(
                f"VastOrder {namespace}/{name} offer {offer_id} no longer available",
                delay=60,
            )
        failed = match.get("machineId") in failed_machines.recent(published)
        if not failed and _has_disk(match, min_disk_gb):
            return [_pick(name, order, match)]

    # Only failed and avoided offers move: the Order already published its offers
    # best-first (preferred subdivision, then price). Re-sorting by price
    # here would undo the placement preference.
    ranked = failed_machines.rank(offers, published, avoid)
    usable = [o for o in ranked if int(o["id"]) not in exclude]
    if not usable:
        raise kopf.TemporaryError(
            f"VastOrder {namespace}/{name} has no usable matching offers yet", delay=60
        )
    fitting = [o for o in usable if _has_disk(o, min_disk_gb)]
    if not fitting:
        largest = max(float(o["diskSpace"]) for o in usable)
        raise DiskTooSmall(
            f"VastOrder {namespace}/{name}: the template needs a disk of {min_disk_gb:g} GB, "
            f"the largest on offer has {largest:.1f} GB; set machine.minDiskGB of the order "
            f"to at least {min_disk_gb:g}",
            delay=60,
        )
    return [_pick(name, order, o) for o in fitting]


def fetch_order_pick(
    namespace: str, name: str, offer_id: int | None = None
) -> OrderPick:
    """The first of :func:`fetch_order_candidates`: the best-ranked or the pinned offer."""
    return fetch_order_candidates(namespace, name, offer_id=offer_id)[0]


def read_secret_value(namespace: str, name: str, key: str) -> str:
    """Read and base64-decode a single key from a namespaced Secret.

    Missing Secret → TemporaryError (retry); missing key → PermanentError.
    Shared by API-key resolution and VastEnvVar value sourcing.
    """
    core = k8s_client.CoreV1Api()
    try:
        secret = core.read_namespaced_secret(name=name, namespace=namespace)
    except k8s_client.ApiException as exc:
        raise kopf.TemporaryError(
            f"Cannot read secret {namespace}/{name}: {exc}", delay=30
        ) from exc

    raw = (secret.data or {}).get(key)
    if not raw:
        raise kopf.PermanentError(f"Secret {namespace}/{name} missing key {key}")
    return base64.b64decode(raw).decode("utf-8").strip()


def resolve_api_key(spec: dict[str, Any], namespace: str) -> str:
    ref = spec.get("apiKeySecretRef")
    if not ref:
        env_key = os.getenv(CONFIG.default_api_key_env)
        if not env_key:
            raise kopf.PermanentError(
                "No apiKeySecretRef set and VAST_API_KEY env var is empty"
            )
        return env_key

    return read_secret_value(namespace, ref["name"], ref.get("key", "VAST_API_KEY"))


DOCKER_CONFIG_KEY = ".dockerconfigjson"


def read_secret_data(namespace: str, name: str) -> dict[str, str]:
    """Every key of a namespaced Secret, base64-decoded."""
    core = k8s_client.CoreV1Api()
    try:
        secret = core.read_namespaced_secret(name=name, namespace=namespace)
    except k8s_client.ApiException as exc:
        raise kopf.TemporaryError(
            f"Cannot read secret {namespace}/{name}: {exc}", delay=30
        ) from exc
    return {
        key: base64.b64decode(value).decode("utf-8")
        for key, value in (secret.data or {}).items()
    }


def docker_login_from_config(config_json: str, registry: str | None) -> str:
    """Turn a kubernetes.io/dockerconfigjson payload into the Vast.ai login form.

    Vast.ai wants one "<registry> <username> <password>" string. A pull secret
    already holds exactly that, base64-encoded in auths[registry].auth, so a
    cluster that can pull the image already has everything needed and no second
    copy of the credential has to be created and kept in step.

    With several registries in one secret the one serving the image wins;
    otherwise a lone entry is unambiguous.
    """
    try:
        auths = (json.loads(config_json) or {}).get("auths") or {}
    except ValueError as exc:
        raise kopf.PermanentError(f"Malformed docker config: {exc}") from exc
    if not auths:
        raise kopf.PermanentError("Docker config has no auths entry")

    chosen = registry if registry in auths else None
    if chosen is None:
        if len(auths) > 1:
            raise kopf.PermanentError(
                f"Docker config has {len(auths)} registries and none matches "
                f"{registry!r}; set imageLoginSecretRef.key to a literal login"
            )
        chosen = next(iter(auths))

    entry = auths[chosen] or {}
    auth = entry.get("auth")
    if auth:
        decoded = base64.b64decode(auth).decode("utf-8")
        username, _, password = decoded.partition(":")
    else:
        username = entry.get("username", "")
        password = entry.get("password", "")
    if not username or not password:
        raise kopf.PermanentError(
            f"Docker config entry for {chosen} has no usable credentials"
        )
    return f"{chosen} {username} {password}"


def read_docker_login(
    namespace: str, name: str, registry: str | None = None
) -> str:
    data = read_secret_data(namespace, name)
    if DOCKER_CONFIG_KEY not in data:
        raise kopf.PermanentError(
            f"Secret {namespace}/{name} has no {DOCKER_CONFIG_KEY}"
        )
    return docker_login_from_config(data[DOCKER_CONFIG_KEY], registry)


def _opt_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _on_excluded_host(
    entry: dict[str, Any], hosts: set[tuple[str, int]] | frozenset[tuple[str, int]]
) -> bool:
    if not hosts:
        return False
    return any(
        (field, value) in hosts
        for field in ("hostId", "machineId")
        if (value := _opt_int(entry.get(field))) is not None
    )


def _generation(obj: dict[str, Any]) -> int:
    metadata = obj.get("metadata")
    if not isinstance(metadata, dict):
        return 0
    return int(metadata.get("generation") or 0)

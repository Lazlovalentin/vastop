"""Handlers for VastTemplate — manage a server-side Vast.ai template.

Lifecycle:
  on_create  → check policy, adopt an identical template left by a lost
               answer or create one, read it back, record hash + id.
  on_update  → same for the new spec. The previous Vast.ai template is kept
               (``status.previousTemplates``) for rollback and deleted later,
               once nothing runs from it and more than ``retainPrevious``
               newer releases exist.
  timer      → re-read the current template (drift, external deletion),
               report inherited account env vars, prune retired templates.
  on_delete  → refuse while a VastInstance or any rental on the account still
               uses one of this resource's templates; then delete them all.

In preserve mode (``CONFIG.preserve_templates``, the default) CI owns the
templates and this controller only reads: a spec is matched with a template
that already exists, retired versions stay, and a deleted VastTemplate keeps
its finalizer until ``HANDOVER_ANNOTATION`` says that its templates have another
owner.

Vast.ai's PUT /template/ rejects callers whose id is not in ``creator_id``
(the SDK never sets it), so a spec change always registers a new template.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
from typing import Any

import kopf
from kubernetes import client as k8s_client

from ..config import CONFIG
from ..resolver import (
    DOCKER_CONFIG_KEY,
    read_docker_login,
    read_secret_value,
    resolve_api_key,
)
from ..template_policy import (
    TemplatePolicy,
    account_env_findings,
    drift,
    normalize_readback,
    normalize_request,
    spec_findings,
    spec_hash,
)
from ..timeutils import seconds_since
from ..vast_client import VastAPIError, VastClient

GROUP = CONFIG.api_group
VERSION = CONFIG.api_version
PLURAL = "vasttemplates"

DEFAULT_RETAIN_PREVIOUS = 1
HANDOVER_ANNOTATION = "vast.ai/templates-handed-over"


def _client_for(spec: dict[str, Any], namespace: str) -> VastClient:
    return VastClient(api_key=resolve_api_key(spec, namespace))


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def _extract_hash(raw: dict[str, Any]) -> tuple[str | None, int | None]:
    """Vast.ai responses sometimes nest the new template; pull hash + id robustly."""
    nodes = [raw]
    if isinstance(raw.get("template"), dict):
        nodes.append(raw["template"])
    if isinstance(raw.get("new"), dict):
        nodes.append(raw["new"])
    hash_id: str | None = None
    template_id: int | None = None
    for node in nodes:
        if hash_id is None:
            hash_id = node.get("hash_id") or node.get("template_hash") or node.get("hash")
        if template_id is None and node.get("id") is not None:
            with contextlib.suppress(TypeError, ValueError):
                template_id = int(node["id"])
    return hash_id, template_id


def _registry_of(image: str | None) -> str | None:
    """Registry host an image reference pulls from, if it names one."""
    if not image or "/" not in image:
        return None
    head = image.split("/", 1)[0]
    if head == "localhost" or "." in head or ":" in head:
        return head
    return None


def _resolve_image_login(spec: dict[str, Any], namespace: str) -> str | None:
    """Registry credential, inline or read from a Secret.

    Vast.ai takes the login as one "<registry> <user> <password>" string, so an
    inline value puts a registry password in the manifest and drags the whole
    template through SOPS -- which in turn makes every other field in it, none
    of them secret, unreadable and unwritable without the decryption key.
    imageLoginSecretRef sources it the way apiKeySecretRef already does, so a
    template can stay plain YAML.

    Vast.ai returns the stored user and password to anyone holding the API
    key (template readback), so the credential must be a read-only pull token.
    """
    ref = spec.get("imageLoginSecretRef")
    if not ref:
        return spec.get("imageLogin")

    key = ref.get("key")
    if key and key != DOCKER_CONFIG_KEY:
        return read_secret_value(namespace, ref["name"], key)
    return read_docker_login(namespace, ref["name"], _registry_of(spec.get("image")))


def _kwargs_from_spec(
    name: str, spec: dict[str, Any], namespace: str
) -> dict[str, Any]:
    return {
        "name": name,
        "image": spec["image"],
        "runtype": spec.get("runtype", "ssh"),
        "disk_gb": int(spec.get("diskGB", 32)),
        "env": dict(spec.get("env") or {}),
        "ports": [int(p) for p in (spec.get("ports") or [])],
        # runtype=args: Vast.ai runs the template's onstart as the container
        # entrypoint (one argv element), so the command travels only as the
        # instance's args list. Seen live 2026-12-21.
        "onstart": None if spec.get("runtype", "ssh") == "args" else spec.get("onstart"),
        "description": spec.get("description"),
        "private": bool(spec.get("private", True)),
        "image_login": _resolve_image_login(spec, namespace),
    }


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()



async def _register(
    client: VastClient,
    kwargs: dict[str, Any],
    logger: logging.Logger,
) -> tuple[str, int | None, bool]:
    """Adopt an identical template already on the account, else create one.

    A create whose answer was lost (timeout, dropped connection) may still
    have registered the template. Retrying blindly leaves an orphan on the
    account for every lost answer, so first look for a template with the same
    name and the same normalized content. Returns (hash, id, adopted).
    """
    wanted = normalize_request(kwargs)
    # A create goes ahead without the search; in preserve mode nothing follows.
    ignored = () if CONFIG.preserve_templates else (VastAPIError,)
    with contextlib.suppress(*ignored):
        for row in await client.find_templates(kwargs["name"]):
            if not drift(wanted, normalize_readback(row)) and row.get("hash_id"):
                logger.info("Adopting existing Vast.ai template %s", row["hash_id"])
                return str(row["hash_id"]), _int_or_none(row.get("id")), True

    if CONFIG.preserve_templates:
        raise kopf.PermanentError(
            "no identical template on Vast.ai, and this operator does not register templates; "
            "publish a version with CI and use templateRef.version"
        )
    raw = await client.create_template(**kwargs)
    hash_id, template_id = _extract_hash(raw)
    if not hash_id:
        # Only the shape is reported: the response echoes env values.
        raise VastAPIError(f"create_template response has no hash (keys: {sorted(raw)})")
    return hash_id, template_id, False


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _verify(
    client: VastClient, hash_id: str, kwargs: dict[str, Any]
) -> list[str] | None:
    """Fields where Vast.ai's copy differs from what we sent; None = template missing."""
    row = await client.get_template(hash_id)
    if row is None:
        return None
    return drift(normalize_request(kwargs), normalize_readback(row))


def _write_registered(
    patch: kopf.Patch,
    *,
    hash_id: str,
    template_id: int | None,
    kwargs: dict[str, Any],
    generation: int,
    differences: list[str] | None,
    adopted: bool,
) -> None:
    patch.status["vastTemplateHash"] = hash_id
    # Also when unknown: the id of the previous template must not stay with this hash.
    patch.status["vastTemplateId"] = template_id
    patch.status["specHash"] = spec_hash(normalize_request(kwargs))
    patch.status["syncedGeneration"] = generation
    patch.status["lastSyncTime"] = _now()
    patch.status["lastVerifyTime"] = _now()
    verb = "Adopted" if adopted else "Created"
    if differences is None:
        patch.status["phase"] = "Failed"
        patch.status["drift"] = ["template not found on Vast.ai after create"]
        patch.status["message"] = f"{verb} {hash_id} but Vast.ai does not return it"
    elif differences:
        # Stop here: instances must not launch from a template that is not
        # what the manifest says.
        patch.status["phase"] = "Drifted"
        patch.status["drift"] = differences
        patch.status["message"] = f"{verb} {hash_id}; Vast.ai stored something else"
    else:
        patch.status["phase"] = "Ready"
        patch.status["drift"] = []
        patch.status["message"] = f"{verb} Vast.ai template {hash_id}"


def _check_policy(spec: dict[str, Any], patch: kopf.Patch) -> TemplatePolicy:
    """Record findings; with policy.enforce, refuse to register the template."""
    policy = TemplatePolicy.from_spec(spec)
    findings = spec_findings(spec, policy)
    patch.status["policyFindings"] = findings
    if findings and policy.enforce:
        patch.status["phase"] = "Invalid"
        patch.status["message"] = "Rejected by spec.policy: " + "; ".join(findings)
        raise kopf.PermanentError(patch.status["message"])
    return policy


async def _register_and_verify(
    spec: dict[str, Any],
    meta: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    logger: logging.Logger,
) -> tuple[str, int | None]:
    _check_policy(spec, patch)
    kwargs = _kwargs_from_spec(name, spec, namespace)
    client = _client_for(spec, namespace)
    try:
        hash_id, template_id, adopted = await _register(client, kwargs, logger)
        differences = await _verify(client, hash_id, kwargs)
    except VastAPIError as exc:
        patch.status["phase"] = "Failed"
        patch.status["message"] = str(exc)
        raise kopf.TemporaryError(str(exc), delay=60) from exc
    except kopf.PermanentError as exc:
        patch.status["phase"] = "Failed"
        patch.status["message"] = str(exc)
        raise
    _write_registered(
        patch, hash_id=hash_id, template_id=template_id, kwargs=kwargs,
        generation=int(meta.get("generation", 1)), differences=differences, adopted=adopted,
    )
    logger.info("Vast.ai template %s id=%s phase=%s", hash_id, template_id, patch.status["phase"])
    return hash_id, template_id


@kopf.on.create(GROUP, VERSION, PLURAL)
async def on_create(
    spec: dict[str, Any],
    meta: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    patch.status["phase"] = "Pending"
    await _register_and_verify(spec, meta, patch, namespace, name, logger)


@kopf.on.update(GROUP, VERSION, PLURAL, field="spec")
async def on_update(
    spec: dict[str, Any],
    status: dict[str, Any],
    meta: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """Register the new release; keep the previous one for rollback."""
    old_hash = status.get("vastTemplateHash")
    old_id = status.get("vastTemplateId")
    new_hash, _new_id = await _register_and_verify(spec, meta, patch, namespace, name, logger)

    # A revert re-adopts a retired version: it is current again, not retired.
    previous = [e for e in status.get("previousTemplates") or [] if e.get("hash") != new_hash]
    if old_hash and new_hash and old_hash != new_hash:
        previous.insert(0, {
            "hash": old_hash,
            "id": old_id,
            "generation": status.get("syncedGeneration"),
            "retiredAt": _now(),
        })
        patch.status["message"] = f"{patch.status['message']} (previous {old_hash} retained)"
    patch.status["previousTemplates"] = previous
    await _prune_previous(spec, namespace, name, previous, patch, logger, current=new_hash)


@kopf.timer(GROUP, VERSION, PLURAL, interval=CONFIG.sync_interval_seconds, idle=30)
async def reconcile(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    hash_id = status.get("vastTemplateHash")
    if not hash_id:
        return
    if status.get("phase") == "Invalid" and status.get("policyFindings"):
        return  # the spec itself is rejected; only a spec edit changes that
    await _prune_previous(
        spec, namespace, name, list(status.get("previousTemplates") or []), patch, logger,
        current=hash_id,
    )
    since = seconds_since(status.get("lastVerifyTime"))
    if since is not None and since < CONFIG.template_verify_seconds:
        return

    client = _client_for(spec, namespace)
    kwargs = _kwargs_from_spec(name, spec, namespace)
    policy = TemplatePolicy.from_spec(spec)
    try:
        differences = await _verify(client, hash_id, kwargs)
        account_keys = (
            (await client.list_env_vars()).keys()
            if policy.allowed_account_env is not None else ()
        )
    except VastAPIError as exc:
        logger.warning("Template verify failed: %s", exc)
        return
    patch.status["lastVerifyTime"] = _now()
    inherited = account_env_findings(account_keys, policy)
    patch.status["inheritedAccountEnv"] = inherited
    _record_verdict(status, patch, hash_id, differences, inherited if policy.enforce else [])


def _record_verdict(
    status: dict[str, Any],
    patch: kopf.Patch,
    hash_id: str,
    differences: list[str] | None,
    blocking_env: list[str],
) -> None:
    """Phase and drift after a readback; ``differences`` None = template gone."""
    if not status.get("specHash"):
        # Registered by an operator before 0.4: report, never block launches
        # on an upgrade because of how an old version serialized the payload.
        patch.status["drift"] = (
            differences if differences is not None else ["template deleted on Vast.ai"]
        )
        return
    if differences is None:
        patch.status["phase"] = "Failed"
        patch.status["drift"] = ["template deleted on Vast.ai"]
        patch.status["message"] = f"Vast.ai template {hash_id} no longer exists"
    elif differences:
        patch.status["phase"] = "Drifted"
        patch.status["drift"] = differences
    elif blocking_env:
        patch.status["phase"] = "Invalid"
        patch.status["message"] = "Rejected by spec.policy: " + "; ".join(blocking_env)
    elif status.get("phase") in ("Drifted", "Failed", "Invalid"):
        # Invalid here came from inherited account env that is now gone.
        patch.status["phase"] = "Ready"
        patch.status["drift"] = []
        patch.status["message"] = f"Vast.ai template {hash_id} verified"


def _instance_refs(namespace: str, name: str) -> list[dict[str, Any]]:
    try:
        listing: dict[str, Any] = _custom().list_namespaced_custom_object(
            group=GROUP, version=VERSION, namespace=namespace, plural="vastinstances",
        )
        items: list[dict[str, Any]] = listing.get("items", [])
    except k8s_client.ApiException as exc:
        raise kopf.TemporaryError(f"Cannot list VastInstances: {exc}", delay=30) from exc
    return [
        i for i in items
        if (ref := (i.get("spec") or {}).get("templateRef") or {}).get("name") == name
        and "version" not in ref
    ]


def _generations_in_use(instances: list[dict[str, Any]], name: str) -> set[int]:
    """Template generations live rentals were launched from ("name@gen" markers)."""
    used: set[int] = set()
    for inst in instances:
        status = inst.get("status") or {}
        for key in ("resolvedTemplate", "rolloverResolvedTemplate"):
            marker = status.get(key) or ""
            ref, _, gen = marker.partition("@")
            if ref == name and gen.isdigit():
                used.add(int(gen))
    return used


def _hashes_in_use(instances: list[dict[str, Any]]) -> set[str]:
    """Template hashes VastInstances recorded at launch (0.5 and later)."""
    return {
        str(value)
        for inst in instances
        for key in ("resolvedTemplateHash", "rolloverResolvedTemplateHash")
        if (value := (inst.get("status") or {}).get(key))
    }


async def _hashes_rented(client: VastClient) -> set[str]:
    """Template hashes of every rental on the account, the operator's or not."""
    return {
        str(row["template_hash_id"])
        for row in await client.list_instances()
        if row.get("template_hash_id")
    }


async def _prune_previous(
    spec: dict[str, Any],
    namespace: str,
    name: str,
    previous: list[dict[str, Any]],
    patch: kopf.Patch,
    logger: logging.Logger,
    current: str | None = None,
) -> None:
    """Delete retired templates beyond retainPrevious that nothing runs from.

    ``current`` is never deleted, even if an older status lists it as retired.
    """
    if current and any(e.get("hash") == current for e in previous):
        previous = [e for e in previous if e.get("hash") != current]
        patch.status["previousTemplates"] = previous
    keep = int(spec.get("retainPrevious", DEFAULT_RETAIN_PREVIOUS))
    candidates = previous[keep:]
    if not candidates or CONFIG.preserve_templates:
        return
    try:
        refs = _instance_refs(namespace, name)
        in_use = _generations_in_use(refs, name)
        client = _client_for(spec, namespace)
        rented = await _hashes_rented(client) | _hashes_in_use(refs)
    except (kopf.TemporaryError, VastAPIError) as exc:
        logger.warning("Not pruning retired templates: %s", exc)
        return

    remaining = previous[:keep]
    for entry in candidates:
        gen = entry.get("generation")
        if entry.get("hash") in rented or (gen is not None and int(gen) in in_use):
            remaining.append(entry)
            continue
        try:
            await client.delete_template(hash_id=entry.get("hash"), template_id=entry.get("id"))
            logger.info("Deleted retired Vast.ai template %s", entry.get("hash"))
        except VastAPIError as exc:
            logger.warning("Could not delete retired template %s: %s", entry.get("hash"), exc)
            remaining.append(entry)
    patch.status["previousTemplates"] = remaining


@kopf.on.delete(GROUP, VERSION, PLURAL)
async def on_delete(
    spec: dict[str, Any],
    status: dict[str, Any],
    meta: dict[str, Any],
    namespace: str,
    name: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    entries = [{"hash": status.get("vastTemplateHash"), "id": status.get("vastTemplateId")}]
    entries += list(status.get("previousTemplates") or [])
    entries = [e for e in entries if e.get("hash") or e.get("id")]
    if not entries:
        logger.info("No vastTemplateHash/Id in status; nothing to delete on Vast.ai")
        return

    users = [i["metadata"]["name"] for i in _instance_refs(namespace, name)]
    if users:
        raise kopf.TemporaryError(
            f"VastTemplate {name} is still referenced by VastInstance(s) {sorted(users)}",
            delay=30,
        )
    if CONFIG.preserve_templates:
        if (meta.get("annotations") or {}).get(HANDOVER_ANNOTATION) != "true":
            raise kopf.TemporaryError(
                f"VastTemplate {name} is kept: this operator does not delete templates. Annotate "
                f"it with {HANDOVER_ANNOTATION}=true once its templates have another owner",
                delay=60,
            )
        logger.info("Templates of %s stay on Vast.ai", name)
        return
    client = _client_for(spec, namespace)
    try:
        rented = await _hashes_rented(client)
    except VastAPIError as exc:
        raise kopf.TemporaryError(f"Cannot check rentals before delete: {exc}", delay=60) from exc
    busy = sorted(str(e["hash"]) for e in entries if e.get("hash") in rented)
    if busy:
        raise kopf.TemporaryError(
            f"Rentals on the account still run from template(s) {busy}", delay=60
        )
    for entry in entries:
        await client.delete_template(hash_id=entry.get("hash"), template_id=entry.get("id"))
        logger.info("Deleted Vast.ai template hash=%s id=%s", entry.get("hash"), entry.get("id"))

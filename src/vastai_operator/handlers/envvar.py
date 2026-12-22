"""Handlers for VastEnvVar — manage an account-level Vast.ai environment variable.

Vast.ai exposes a per-account key/value store ("environment variables" /
"secrets", REST path /secrets/) that is injected into every instance launched on
the account. Each VastEnvVar custom resource owns exactly one such entry.

Lifecycle:
  on_create  → SDK create_env_var(key, value); record key + value hash in status.
  on_update  → value change → update_env_var; key rename → delete old + create new.
  on_delete  → SDK delete_env_var(key).
  reconcile  → timer recreates the entry if it vanished from the account and
               re-pushes the value when the (possibly Secret-sourced) value drifts
               from the last-synced hash.

Value sources (exactly one): spec.value (inline), spec.valueFrom.secretKeyRef
(whole value from a Secret), or spec.valueTemplate — a template string with
$(VAR) placeholders filled from Secrets, for values that mix public and secret
parts (e.g. a connection URL with an embedded password).

The Vast.ai-side key is the identity; status.vastKey tracks it so a spec rename
can delete the old entry. Values are never written to status — only a sha256
hash (status.valueHash) so drift is observable without leaking the secret.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
from collections.abc import Iterable
from typing import Any

import kopf

from .. import account_env
from ..config import CONFIG
from ..resolver import read_secret_value, resolve_api_key
from ..vast_client import VastAPIError, VastClient

GROUP = CONFIG.api_group
VERSION = CONFIG.api_version
PLURAL = "vastenvvars"


def _client_for(spec: dict[str, Any], namespace: str) -> VastClient:
    return VastClient(api_key=resolve_api_key(spec, namespace))


def _env_key(spec: dict[str, Any], name: str) -> str:
    """Vast.ai-side variable name; defaults to the resource name."""
    return str(spec.get("key") or name)


def _apply_encoding(spec: dict[str, Any], value: str) -> str:
    """Encode the resolved value for transport to Vast.ai.

    The /secrets/ API rejects any value containing a newline: a two-line value
    returns 400 Bad Request while the same value on one line is accepted. That
    makes PEM material - certificates and private keys - impossible to deliver
    verbatim, so base64 is offered as an explicit opt-in and whatever consumes
    the variable on the instance decodes it again.
    """
    encoding = str(spec.get("encoding") or "none")
    if encoding == "none":
        return value
    if encoding == "base64":
        return base64.b64encode(value.encode("utf-8")).decode("ascii")
    raise kopf.PermanentError(f"unsupported spec.encoding {encoding!r}")


def _resolve_value(spec: dict[str, Any], namespace: str) -> str:
    """Inline spec.value, else spec.valueTemplate, else spec.valueFrom.secretKeyRef.

    The result is what gets pushed to Vast.ai, encoding included, so the value
    hash recorded in status describes the transported form and drift detection
    stays consistent across create, update and reconcile.
    """
    if spec.get("value") is not None:
        return _apply_encoding(spec, str(spec["value"]))
    template = spec.get("valueTemplate")
    if template:
        value = str(template["template"])
        for var in template.get("vars") or []:
            ref = var["secretKeyRef"]
            secret = read_secret_value(namespace, ref["name"], ref["key"])
            value = value.replace(f"$({var['name']})", secret)
        return _apply_encoding(spec, value)
    ref = (spec.get("valueFrom") or {}).get("secretKeyRef")
    if not ref:
        raise kopf.PermanentError(
            "VastEnvVar requires spec.value, spec.valueFrom.secretKeyRef"
            " or spec.valueTemplate"
        )
    return _apply_encoding(
        spec, read_secret_value(namespace, ref["name"], ref["key"])
    )


CHUNK_LIMIT = 256


def _chunk_keys(key: str, count: int) -> list[str]:
    """Every Vast.ai-side name a chunked variable occupies."""
    return [f"{key}_{i}" for i in range(count)]


def _desired_entries(
    spec: dict[str, Any], name: str, namespace: str
) -> tuple[str, dict[str, str], int]:
    """Map one VastEnvVar onto the account entries it owns.

    Unchunked, that is a single entry under the key itself. Chunked, it is
    <key>_0..<key>_N-1, because the /secrets/ API caps a value at 256
    characters and no certificate or key fits in that, base64 included.

    There is deliberately no <key>_CHUNKS counter: the same account caps the
    number of entries at 16, and one counter per chunked variable is a slot
    that a chunk needs more. The consumer reads consecutive indexes until one
    is missing, and catches a short read by checking that what it decodes is
    actually a certificate.
    """
    key = _env_key(spec, name)
    value = _resolve_value(spec, namespace)
    if not spec.get("chunked"):
        return key, {key: value}, 0

    parts = [
        value[i : i + CHUNK_LIMIT] for i in range(0, len(value), CHUNK_LIMIT)
    ] or [""]
    entries = {f"{key}_{index}": part for index, part in enumerate(parts)}
    return key, entries, len(parts)


def _owned_keys(key: str, chunk_count: int) -> list[str]:
    """Account entries a previously-synced resource is holding."""
    return _chunk_keys(key, chunk_count) if chunk_count else [key]


async def _other_owner(
    spec: dict[str, Any], namespace: str, name: str, keys: Iterable[str]
) -> str | None:
    """The VastEnvVar that already writes one of ``keys``. Two of them would
    overwrite each other's value, and deleting one would remove the other's."""
    api_key = resolve_api_key(spec, namespace)
    for key in keys:
        try:
            owners = await account_env.owners(key, api_key)
        except VastAPIError as exc:
            raise kopf.TemporaryError(str(exc), delay=30) from exc
        if owners and owners[0] != f"{namespace}/{name}":
            return owners[0]
    return None


async def _shared(spec: dict[str, Any], namespace: str, name: str, key: str) -> bool:
    """Whether another VastEnvVar needs the entry after this one is deleted."""
    try:
        owners = await account_env.owners(key, resolve_api_key(spec, namespace))
    except VastAPIError as exc:
        raise kopf.TemporaryError(str(exc), delay=30) from exc
    return any(owner != f"{namespace}/{name}" for owner in owners)


async def _claim(
    spec: dict[str, Any], namespace: str, name: str, keys: Iterable[str], patch: kopf.Patch
) -> None:
    owner = await _other_owner(spec, namespace, name, keys)
    if owner:
        patch.status["phase"] = "Failed"
        patch.status["message"] = f"the Vast.ai env var belongs to VastEnvVar {owner}"
        raise kopf.TemporaryError(patch.status["message"], delay=60)


def _value_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


@kopf.on.create(GROUP, VERSION, PLURAL)
async def on_create(
    spec: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    key, entries, chunk_count = _desired_entries(spec, name, namespace)
    value = _resolve_value(spec, namespace)
    client = _client_for(spec, namespace)
    patch.status["phase"] = "Pending"
    await _claim(spec, namespace, name, entries, patch)
    try:
        for entry_key, entry_value in entries.items():
            await client.create_env_var(entry_key, entry_value)
    except VastAPIError as exc:
        patch.status["phase"] = "Failed"
        patch.status["message"] = str(exc)
        raise kopf.TemporaryError(str(exc), delay=60) from exc

    patch.status["phase"] = "Ready"
    patch.status["vastKey"] = key
    patch.status["chunkCount"] = chunk_count
    patch.status["valueHash"] = _value_hash(value)
    patch.status["lastSyncTime"] = _now()
    patch.status["message"] = (
        f"Created Vast.ai env var {key}"
        if not chunk_count
        else f"Created Vast.ai env var {key} in {chunk_count} chunks"
    )
    logger.info(patch.status["message"])


@kopf.on.update(GROUP, VERSION, PLURAL, field="spec")
async def on_update(
    spec: dict[str, Any],
    status: dict[str, Any],
    patch: kopf.Patch,
    namespace: str,
    name: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    new_key, entries, chunk_count = _desired_entries(spec, name, namespace)
    old_key = status.get("vastKey") or new_key
    old_chunks = int(status.get("chunkCount") or 0)
    value = _resolve_value(spec, namespace)
    new_hash = _value_hash(value)
    client = _client_for(spec, namespace)
    await _claim(spec, namespace, name, entries, patch)

    # Entries the previous sync left on the account that this one no longer
    # owns: a rename, a switch in or out of chunking, or a value that now needs
    # fewer parts. Left behind they would shadow the real value on the instance.
    stale = [
        k
        for k in _owned_keys(old_key, old_chunks)
        if k not in entries
    ]

    try:
        if new_key != old_key or chunk_count != old_chunks:
            # The Vast.ai key is the identity, so a change of shape or name is
            # create-new then drop-old rather than an update in place.
            for entry_key, entry_value in entries.items():
                await client.create_env_var(entry_key, entry_value)
            msg = (
                f"Renamed Vast.ai env var {old_key} -> {new_key}"
                if new_key != old_key
                else f"Reshaped Vast.ai env var {new_key} into {chunk_count} chunks"
            )
        elif new_hash != status.get("valueHash"):
            for entry_key, entry_value in entries.items():
                await client.update_env_var(entry_key, entry_value)
            msg = f"Updated Vast.ai env var {new_key}"
        else:
            msg = f"Vast.ai env var {new_key} already in sync"

        for entry_key in stale:
            await client.delete_env_var(entry_key)
    except VastAPIError as exc:
        patch.status["phase"] = "Failed"
        patch.status["message"] = str(exc)
        raise kopf.TemporaryError(str(exc), delay=60) from exc

    patch.status["phase"] = "Ready"
    patch.status["vastKey"] = new_key
    patch.status["chunkCount"] = chunk_count
    patch.status["valueHash"] = new_hash
    patch.status["lastSyncTime"] = _now()
    patch.status["message"] = msg
    logger.info(msg)


@kopf.on.delete(GROUP, VERSION, PLURAL, retries=3)
async def on_delete(
    spec: dict[str, Any],
    status: dict[str, Any],
    namespace: str,
    name: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """Remove the account-level entry, without ever wedging the resource.

    status.vastKey is written only after a create succeeded, so its absence
    means there is almost certainly nothing on the account to remove. The delete
    is still attempted, in case the status patch was lost after a successful
    create, but its failure is not allowed to block deletion: /secrets/ answers
    400 - not 404 - for a key that does not exist, so _is_not_found cannot
    swallow it and the finalizer would hold the resource in Terminating
    forever. A resource that did reach Ready retries a few times first, so a
    transient API failure does not orphan the entry.
    """
    client = _client_for(spec, namespace)
    recorded = status.get("vastKey")
    key = recorded or _env_key(spec, name)
    keys = [
        entry_key for entry_key in _owned_keys(key, int(status.get("chunkCount") or 0))
        if not await _shared(spec, namespace, name, entry_key)
    ]

    if recorded:
        for entry_key in keys:
            await client.delete_env_var(entry_key)
        logger.info("Deleted Vast.ai env var %s", key)
        return

    for entry_key in keys:
        try:
            await client.delete_env_var(entry_key)
        except VastAPIError as exc:
            logger.warning(
                "Vast.ai env var %s was never registered, nothing to delete: %s",
                entry_key,
                exc,
            )
        else:
            logger.info("Deleted Vast.ai env var %s", entry_key)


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
    """Re-assert desired state: recreate if the key vanished, re-push on value drift.

    The account listing masks values, so drift is detected by comparing the
    freshly-resolved value hash against status.valueHash (what we last pushed),
    not by reading the value back. This also heals a rotated source Secret —
    spec doesn't change, so on_update never fires, but the resolved hash does.
    """
    if status.get("phase") not in ("Ready", "Failed"):
        return  # let create/update settle first

    key, entries, chunk_count = _desired_entries(spec, name, namespace)
    value = _resolve_value(spec, namespace)
    desired_hash = _value_hash(value)
    client = _client_for(spec, namespace)
    await _claim(spec, namespace, name, entries, patch)

    try:
        existing = await client.list_env_vars()
    except VastAPIError as exc:
        logger.warning("env var reconcile list failed: %s", exc)
        return

    # A chunked variable is only intact when every part is still on the
    # account; one missing part yields a truncated value on the instance,
    # which is worse than none at all.
    missing = [k for k in entries if k not in existing]

    try:
        if missing:
            for entry_key in missing:
                await client.create_env_var(entry_key, entries[entry_key])
            action = f"Recreated drifted Vast.ai env var {key}"
        elif desired_hash != status.get("valueHash"):
            for entry_key, entry_value in entries.items():
                await client.update_env_var(entry_key, entry_value)
            action = f"Re-synced Vast.ai env var {key} value"
        else:
            if status.get("phase") != "Ready":
                patch.status["phase"] = "Ready"
            return
    except VastAPIError as exc:
        patch.status["phase"] = "Failed"
        patch.status["message"] = str(exc)
        raise kopf.TemporaryError(str(exc), delay=60) from exc

    patch.status["phase"] = "Ready"
    patch.status["vastKey"] = key
    patch.status["chunkCount"] = chunk_count
    patch.status["valueHash"] = desired_hash
    patch.status["lastSyncTime"] = _now()
    patch.status["message"] = action
    logger.info(action)

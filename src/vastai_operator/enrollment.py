"""Launch records: which rental may get which worker certificate.

Before a rental is paid for, the operator stores a VastEnrollment named after
the launch id. It holds the digest of a one-time token, never the token, which
goes only into the env of that one rental. Once the rental is seen on Vast.ai
with the label and the template hash of the record, its id is written into the
record. Only then does ``enrollment_service.py`` ask for a certificate.

The operator writes ``spec``, the service writes ``status``; RBAC keeps them
apart. An identity is valid while its record exists, has a ``rentalId`` and no
``revokedAt``. Every destroy goes through :func:`revoke_rental` first.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import secrets
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

import kopf
from kubernetes import client as k8s_client

from . import leadership
from .cloudflare.naming import launch_env, new_route
from .config import CONFIG
from .labels import operation_id, owner_uid
from .leadership import NotLeaderError, NotSentError
from .timeutils import seconds_since

if TYPE_CHECKING:
    from .operations import Ref
    from .resolver import TemplateSpec
    from .vast_client import VastClient

logger = logging.getLogger(__name__)

PLURAL = "vastenrollments"
OWNER_LABEL = "vast.ai/instance-uid"
TOKEN_ENV = "VASTOP_ENROLLMENT_TOKEN"
URL_ENV = "VASTOP_ENROLLMENT_URL"

# A certificate lives 24 hours at most; after that a revoked record has no use.
KEEP_REVOKED_SECONDS = 25 * 3600.0
API_TIMEOUT_SECONDS = 10


class EnrollmentError(kopf.TemporaryError):
    """A launch record could not be read or written; nothing may depend on it."""


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def enabled() -> bool:
    return bool(CONFIG.enrollment_url)


def token_digest(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def expired(spec: Mapping[str, Any]) -> bool:
    """Whether the token is too old. An unreadable time counts as expired."""
    age = seconds_since(spec.get("expiresAt"))
    return age is None or age >= 0


def collection() -> dict[str, Any]:
    return {
        "group": CONFIG.api_group,
        "version": CONFIG.api_version,
        "namespace": CONFIG.enrollment_namespace,
        "plural": PLURAL,
        "_request_timeout": API_TIMEOUT_SECONDS,
    }


async def call(what: str, fn: Callable[[], Any]) -> Any:
    try:
        return await asyncio.to_thread(fn)
    except NotLeaderError:
        raise
    except k8s_client.ApiException as exc:
        raise EnrollmentError(f"cannot {what}: {exc.status}", delay=30) from exc
    except Exception as exc:
        raise EnrollmentError(f"cannot {what}: {type(exc).__name__}", delay=30) from exc


async def write(what: str, fn: Callable[[], Any]) -> Any:
    """Like a Vast.ai write: only the active operator may change an identity."""

    def _guarded() -> Any:
        try:
            leadership.guard()
        except NotLeaderError as exc:
            raise NotSentError(str(exc)) from exc
        return fn()

    return await call(what, _guarded)


def _record(
    ref: Ref, launch_id: str, generation: int, template: TemplateSpec, token: str
) -> dict[str, Any]:
    binding = template.binding or {}
    route = new_route(binding["name"], ref.name)
    expires = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=CONFIG.enrollment_ttl_seconds)
    return {
        "apiVersion": f"{CONFIG.api_group}/{CONFIG.api_version}",
        "kind": "VastEnrollment",
        "metadata": {"name": launch_id, "labels": {OWNER_LABEL: ref.uid}},
        "spec": {
            "instance": {"namespace": ref.namespace, "name": ref.name, "uid": ref.uid},
            "generation": generation,
            "role": binding["name"],
            "version": binding["version"],
            "templateHash": binding["hashId"],
            "tokenDigest": token_digest(token),
            "expiresAt": expires.isoformat(),
            **({"route": route} if route else {}),
        },
    }


async def register(
    ref: Ref, launch_id: str, generation: int, template: TemplateSpec
) -> dict[str, str]:
    """Store the record of a launch; returns the env for that one rental."""
    token = secrets.token_hex(32)
    body = _record(ref, launch_id, generation, template, token)
    await write("create VastEnrollment", lambda: _custom().create_namespaced_custom_object(
        **collection(), body=body
    ))
    return {
        URL_ENV: CONFIG.enrollment_url, TOKEN_ENV: token, **launch_env(body["spec"].get("route")),
    }


async def preflight(ref: Ref, template: TemplateSpec) -> None:
    """Before a rental is destroyed to replace it: could a record be stored?"""
    body = _record(ref, secrets.token_hex(6), 1, template, secrets.token_hex(32))
    await write("create VastEnrollment", lambda: _custom().create_namespaced_custom_object(
        **collection(), body=body, dry_run="All"
    ))


async def discard(launch_id: str) -> None:
    """Vast.ai refused the launch. A record left behind is harmless: it is never
    bound to a rental and goes away when its token has expired."""
    try:
        await _delete(launch_id)
    except EnrollmentError as exc:
        logger.warning("Unused enrollment %s not removed yet: %s", launch_id, exc)


async def _delete(name: str) -> None:
    def _send() -> None:
        try:
            _custom().delete_namespaced_custom_object(**collection(), name=name)
        except k8s_client.ApiException as exc:
            if exc.status != 404:
                raise

    await write("delete VastEnrollment", _send)


async def records(uid: str) -> list[dict[str, Any]]:
    listing = await call("list VastEnrollments", lambda: _custom().list_namespaced_custom_object(
        **collection(), label_selector=f"{OWNER_LABEL}={uid}"
    ))
    return list(listing["items"])


async def _patch_spec(record: Mapping[str, Any], fields: dict[str, Any]) -> None:
    """Compare-and-swap, so that nothing is decided on an outdated record."""
    meta = record["metadata"]
    body = {
        "metadata": {"uid": meta["uid"], "resourceVersion": meta["resourceVersion"]},
        "spec": fields,
    }
    await write("update VastEnrollment", lambda: _custom().patch_namespaced_custom_object(
        **collection(), name=meta["name"], body=body
    ))


async def _revoke(record: Mapping[str, Any], reason: str) -> None:
    await _patch_spec(record, {
        "revokedAt": dt.datetime.now(dt.UTC).isoformat(), "revokedReason": reason,
    })
    spec = record["spec"]
    logger.info(
        "Revoked the identity of rental %s generation %s: %s",
        spec["rentalId"], spec["generation"], reason,
    )


async def revoke_rental(uid: str, rental_id: int) -> None:
    """Call before a rental is destroyed. An error must stop the destroy: the
    host could keep its certificate and renew it."""
    if not enabled():
        return
    for record in await records(uid):
        spec = record["spec"]
        if spec.get("rentalId") == rental_id and not spec.get("revokedAt"):
            await _revoke(record, "the rental is being destroyed")


async def remove_all(uid: str) -> None:
    """The VastInstance is being deleted: none of its rentals is trusted any more,
    also not one that stays on Vast.ai because of ObserveOnly."""
    if not enabled():
        return
    for record in await records(uid):
        await _delete(record["metadata"]["name"])


async def reconcile(
    client: VastClient, ref: Ref, status: Mapping[str, Any], *, lost: bool
) -> None:
    """Bind new records to their rentals and revoke those without one.

    ``status`` is what was stored before this tick; ``lost`` says that the
    serving rental was already missing on Vast.ai then.
    """
    rentals = {
        int(status[key]) for key in ("instanceId", "rolloverInstanceId") if status.get(key)
    }
    unbound = {}
    bound = set()
    for record in await records(ref.uid):
        name, spec = record["metadata"]["name"], record["spec"]
        rental = spec.get("rentalId")
        if spec.get("revokedAt"):
            if (seconds_since(spec["revokedAt"]) or 0) > KEEP_REVOKED_SECONDS:
                await _delete(name)
        elif rental is None:
            if expired(spec):
                await _delete(name)
            else:
                unbound[name] = record
        elif rental not in rentals:
            await _revoke(record, "the VastInstance does not use the rental any more")
        elif lost and rental == status.get("instanceId") and await _is_gone(client, rental):
            await _revoke(record, "the rental is gone from Vast.ai")
        else:
            bound.add(rental)
    if unbound:
        for rental in sorted(rentals - bound):
            await _bind(client, ref, rental, unbound)


async def _is_gone(client: VastClient, rental: int) -> bool:
    return await client.get_instance(rental) is None


async def _bind(
    client: VastClient, ref: Ref, rental: int, unbound: Mapping[str, dict[str, Any]]
) -> None:
    """The label on Vast.ai says which launch made the rental, the hash what it runs."""
    state = await client.get_instance(rental)
    if state is None or owner_uid(state.label) != ref.uid:
        return
    record = unbound.get(operation_id(state.label) or "")
    if record is None:
        return
    if state.template_hash != record["spec"]["templateHash"]:
        logger.warning(
            "Rental %s gets no identity: it runs template %s, not the one it was launched from",
            rental, state.template_hash,
        )
        return
    await _patch_spec(record, {"rentalId": rental})
    logger.info("Bound launch %s to rental %s", record["metadata"]["name"], rental)

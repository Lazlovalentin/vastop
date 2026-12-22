"""Account-level env vars. Vast.ai injects every one of them into every rental.

A rental of a versioned template starts only when the account holds nothing but
the names the operator's policy allows, and the names the role needs. Only
names are read and reported, never values.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import kopf
from kubernetes import client as k8s_client

from .config import CONFIG
from .release_policy import RolePolicy
from .resolver import resolve_api_key
from .vast_client import VastAPIError, VastClient


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


async def problems(client: VastClient, api_key: str, role: RolePolicy) -> list[str]:
    """Why nothing may be rented on this account for ``role`` now."""
    present = await client.account_env_names()
    allowed = CONFIG.release_policy.account_env
    found = [f"account env {name} is not allowed" for name in sorted(present - allowed)]
    found += [
        f"account env {name} is missing" for name in sorted(role.required_account_env - present)
    ]
    for name in sorted(present & allowed):
        claims = await owners(name, api_key)
        if len(claims) > 1:
            found.append(f"account env {name} has several owners: {', '.join(claims)}")
    return found


async def owners(name: str, api_key: str) -> list[str]:
    """VastEnvVars (``namespace/name``) that write this name on the account of
    ``api_key``, oldest first. Only the first may do so."""
    return await asyncio.to_thread(_owners, name, api_key)


def _owners(name: str, api_key: str) -> list[str]:
    try:
        listing: Any = _custom().list_cluster_custom_object(
            group=CONFIG.api_group, version=CONFIG.api_version, plural="vastenvvars"
        )
    except k8s_client.ApiException as exc:
        raise VastAPIError(f"cannot list VastEnvVars: {exc.status}") from exc
    claims = [
        (str(meta.get("creationTimestamp")), str(meta.get("uid")),
         f"{meta['namespace']}/{meta['name']}")
        for item in listing.get("items", [])
        if (meta := item["metadata"]) and _writes(item, name) and _account_is(item, api_key)
    ]
    return [claim[-1] for claim in sorted(claims)]


def _writes(item: dict[str, Any], name: str) -> bool:
    spec = item.get("spec") or {}
    key = str(spec.get("key") or item["metadata"]["name"])
    if spec.get("chunked"):
        return re.fullmatch(re.escape(key) + r"_\d+", name) is not None
    return key == name


def _account_is(item: dict[str, Any], api_key: str) -> bool:
    try:
        return resolve_api_key(item["spec"], item["metadata"]["namespace"]) == api_key
    except (kopf.TemporaryError, kopf.PermanentError):
        return False  # without a key it cannot write anything either

"""Operator side: the route of a launch, and the VastTunnel that asks for it.

The route is made once, before the rental, and kept in the VastEnrollment of the
launch. That record is the authority: the tunnel controller compares a VastTunnel
with it and ignores one that was edited or made by hand. A VastTunnel exists only
while its rental has a valid identity; deleting it removes tunnel and DNS.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from kubernetes import client as k8s_client

from .. import enrollment
from ..config import CONFIG

if TYPE_CHECKING:
    from ..operations import Ref

logger = logging.getLogger(__name__)

PLURAL = "vasttunnels"


def _custom() -> k8s_client.CustomObjectsApi:
    return k8s_client.CustomObjectsApi()


def tunnel_spec(record: Mapping[str, Any]) -> dict[str, Any]:
    """What the VastTunnel of a launch must say."""
    spec = record["spec"]
    return {
        "instance": {"name": spec["instance"]["name"], "uid": spec["instance"]["uid"]},
        "rentalId": spec["rentalId"],
        "generation": spec["generation"],
        "role": spec["role"],
        "route": dict(spec["route"]),
    }


def active(record: Mapping[str, Any]) -> bool:
    spec = record["spec"]
    return bool(spec.get("route") and spec.get("rentalId") and not spec.get("revokedAt"))


def _collection(namespace: str) -> dict[str, Any]:
    return {**enrollment.collection(), "namespace": namespace, "plural": PLURAL}


async def reconcile(ref: Ref) -> None:
    """One VastTunnel per confirmed rental with a route, none for any other."""
    if CONFIG.cloudflare is None:
        return
    wanted = {
        record["metadata"]["name"]: record
        for record in await enrollment.records(ref.uid) if active(record)
    }
    listing = await enrollment.call("list VastTunnels", lambda: (
        _custom().list_namespaced_custom_object(
            **_collection(ref.namespace), label_selector=f"{enrollment.OWNER_LABEL}={ref.uid}"
        )
    ))
    existing = {item["metadata"]["name"]: item["metadata"] for item in listing["items"]}
    for name in sorted(wanted.keys() - existing.keys()):
        await _create(ref, name, wanted[name])
    for name in sorted(existing.keys() - wanted.keys()):
        if not existing[name].get("deletionTimestamp"):
            await _delete(ref, name, existing[name]["uid"])


async def _create(ref: Ref, name: str, record: Mapping[str, Any]) -> None:
    group_version = f"{CONFIG.api_group}/{CONFIG.api_version}"
    body = {
        "apiVersion": group_version,
        "kind": "VastTunnel",
        "metadata": {
            "name": name,
            "labels": {enrollment.OWNER_LABEL: ref.uid},
            # Not blockOwnerDeletion: Cloudflare must never hold up a VastInstance.
            "ownerReferences": [{
                "apiVersion": group_version, "kind": "VastInstance",
                "name": ref.name, "uid": ref.uid,
            }],
        },
        "spec": tunnel_spec(record),
    }
    await enrollment.write("create VastTunnel", lambda: (
        _custom().create_namespaced_custom_object(**_collection(ref.namespace), body=body)
    ))
    logger.info("Asked for tunnel %s for rental %s", name, record["spec"]["rentalId"])


async def _delete(ref: Ref, name: str, uid: str) -> None:
    options = k8s_client.V1DeleteOptions(preconditions=k8s_client.V1Preconditions(uid=uid))

    def _send() -> None:
        try:
            _custom().delete_namespaced_custom_object(
                **_collection(ref.namespace), name=name, body=options
            )
        except k8s_client.ApiException as exc:
            if exc.status != 404:
                raise

    await enrollment.write("delete VastTunnel", _send)
    logger.info("Tunnel %s is no longer needed", name)

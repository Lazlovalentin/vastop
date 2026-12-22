"""What the tunnel controller does, without kopf.

One remotely managed tunnel, one ingress rule to loopback and one proxied CNAME
per VastTunnel. Rules that keep other people's resources safe:

* Nothing is sent to Cloudflare before the VastEnrollment of the launch confirms
  every field of the VastTunnel, and before account and zone are in the status.
* The tunnel name holds a random UUID that was stored before the first call. A
  create without an answer is therefore looked up by name, never just repeated.
* A DNS record is ours when its comment holds the uid of the VastTunnel or it
  points to our tunnel. Any other record stays, also when it is in the way.

Status is written straight to the API server, because an intent has to be stored
before the call it belongs to; a kopf patch is applied after the handler.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from kubernetes import client as k8s_client

from .. import enrollment
from ..config import CONFIG, OperatorConfig
from ..timeutils import seconds_since
from .api import CloudflareApi, CloudflareError, DnsRecord, Tunnel
from .routes import PLURAL, active, tunnel_spec

logger = logging.getLogger(__name__)

FINALIZER = "vast.ai/tunnel-finalizer"
# Three calls per tunnel and check; Cloudflare allows 1200 calls in 5 minutes.
CHECK_SECONDS = 60.0
# How long a create without an answer may still show up. Longer than its timeout.
SETTLE_SECONDS = 60.0
# A tunnel this young may belong to a VastTunnel that was listed too early.
ORPHAN_SECONDS = 900.0
_ROUTE_NAME = re.compile(r"[a-z0-9-]{1,27}[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")

Object = dict[str, Any]


class RefusedError(Exception):
    """Needs a person or another object to change; repeating the call is no use."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class CleanupPendingError(Exception):
    def __init__(self, message: str, delay: float = 15.0) -> None:
        super().__init__(message)
        self.delay = max(delay, 15.0)


def route_name(obj: Mapping[str, Any]) -> str:
    """The tunnel's name at Cloudflare: the first label of its hostname."""
    return str(obj["spec"]["route"]["hostname"]).split(".", 1)[0]


def dns_target(tunnel_id: str) -> str:
    return f"{tunnel_id}.cfargotunnel.com"


def _marker(obj: Mapping[str, Any]) -> str:
    return f"vastop {obj['metadata']['uid']}"


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def condition(status: Mapping[str, Any], kind: str) -> dict[str, Any]:
    return next((c for c in status.get("conditions") or [] if c["type"] == kind), {})


class Tunnels:
    def __init__(self, k8s: Any, cloudflare: CloudflareApi, config: OperatorConfig = CONFIG) -> None:
        if config.cloudflare is None:
            raise ValueError("VAST_CLOUDFLARE is not set")
        self._k8s = k8s
        self._cf = cloudflare
        self._settings = config.cloudflare
        self._collection = {
            "group": config.api_group, "version": config.api_version, "plural": PLURAL,
            "_request_timeout": enrollment.API_TIMEOUT_SECONDS,
        }
        # A timer tick that is still running must not create what a deletion
        # has already looked for.
        self._locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)

    def reconcile(self, namespace: str, name: str, uid: str) -> None:
        with self._locks[uid]:
            obj = self._read(namespace, name, uid)
            if obj is None or obj["metadata"].get("deletionTimestamp") or _recently_checked(obj):
                return
            if FINALIZER not in (obj["metadata"].get("finalizers") or []):
                return  # without it nobody would clean up
            try:
                tunnel = self._provision(obj)
            except RefusedError as exc:
                self._set_status(obj, _failed(obj, "Failed", exc.reason, str(exc)))
                logger.warning("%s/%s: %s", namespace, name, exc)
            except CloudflareError as exc:
                logger.warning("%s/%s: %s", namespace, name, exc)
                # An outage of the API says nothing about a route that works.
                if condition(obj["status"], "Provisioned").get("status") != "True":
                    self._set_status(obj, _failed(obj, "Pending", "CloudflareError", str(exc)))
            else:
                self._set_status(obj, _provisioned(obj, tunnel))

    def cleanup(self, namespace: str, name: str, uid: str) -> None:
        """Remove what this object made. Raises until nothing is left."""
        with self._locks[uid]:
            obj = self._read(namespace, name, uid)
            if obj is not None and obj["status"].get("accountId"):
                if obj["status"].get("phase") != "Revoking":
                    self._set_status(obj, {"phase": "Revoking"})
                try:
                    self._remove(obj)
                except CloudflareError as exc:
                    raise CleanupPendingError(str(exc), exc.retry_after) from exc
        self._locks.pop(uid, None)

    def orphans(self) -> list[str]:
        """Names of tunnels that look like ours but have no VastTunnel. They are
        only reported: another cluster may use the same account."""
        tunnels = self._cf.list_tunnels(self._settings.account_id)
        listing = self._k8s.list_cluster_custom_object(**self._collection)
        known = {route_name(obj) for obj in listing["items"]}
        return sorted(
            t.name for t in tunnels
            if t.name not in known and _ROUTE_NAME.fullmatch(t.name) and _older(t, ORPHAN_SECONDS)
        )

    def _provision(self, obj: Object) -> Tunnel:
        port = self._registered(obj)
        status = obj["status"]
        if not status.get("accountId"):
            self._set_status(obj, {
                "accountId": self._settings.account_id, "zoneId": self._settings.zone_id,
                "phase": "Pending",
            })
        tunnel = self._tunnel(obj)
        self._ingress(obj, tunnel, port)
        self._dns(obj, tunnel)
        return tunnel

    def _registered(self, obj: Object) -> int:
        """The registry decides, not the VastTunnel. Returns the agent's port."""
        meta, spec = obj["metadata"], obj["spec"]
        try:
            record = self._k8s.get_namespaced_custom_object(
                **enrollment.collection(), name=meta["name"]
            )
        except k8s_client.ApiException as exc:
            if exc.status != 404:
                raise
            raise RefusedError("NotRegistered", "there is no launch record of this name") from None
        if not active(record):
            raise RefusedError("NotRegistered", "the launch has no valid identity")
        if (
            record["spec"]["instance"]["namespace"] != meta["namespace"]
            or tunnel_spec(record) != spec
        ):
            raise RefusedError("NotRegistered", "the spec differs from the launch record")
        port = self._settings.ports.get(spec["role"])
        if port is None:
            raise RefusedError("RoleNotAllowed", f"role {spec['role']} has no public route")
        if spec["route"]["hostname"] != f"{route_name(obj)}.{self._settings.zone}":
            raise RefusedError("ZoneChanged", f"the hostname is not in zone {self._settings.zone}")
        return port

    def _tunnel(self, obj: Object) -> Tunnel:
        status, name = obj["status"], route_name(obj)
        account = status["accountId"]
        if status.get("tunnelId"):
            tunnel = self._cf.get_tunnel(account, status["tunnelId"])
            if tunnel is None:
                # Somebody cut this rental off. A new tunnel would undo that.
                raise RefusedError("TunnelDeleted", "the tunnel was deleted at Cloudflare")
            if tunnel.name != name:
                raise RefusedError("TunnelRenamed", "the tunnel was renamed at Cloudflare")
            return tunnel
        found = self._cf.find_tunnels(account, name)
        if len(found) > 1:
            raise RefusedError("Ambiguous", f"Cloudflare has {len(found)} tunnels named {name}")
        if found:
            tunnel = found[0]
        else:
            self._announce_create(obj)
            tunnel = self._cf.create_tunnel(account, name)
            logger.info("Created tunnel %s", name)
        self._set_status(obj, {"tunnelId": tunnel.id, "createRequestedAt": None})
        return tunnel

    def _announce_create(self, obj: Object) -> None:
        """Remember that a create is on its way; wait for an earlier one."""
        if _unsettled(obj):
            raise CloudflareError("waiting for the result of an earlier create")
        self._set_status(obj, {"createRequestedAt": _now()})

    def _ingress(self, obj: Object, tunnel: Tunnel, port: int) -> None:
        wanted = [
            {"hostname": obj["spec"]["route"]["hostname"], "service": f"http://127.0.0.1:{port}"},
            {"service": "http_status:404"},
        ]
        account = obj["status"]["accountId"]
        if self._cf.ingress(account, tunnel.id) != wanted:
            self._cf.set_ingress(account, tunnel.id, wanted)
            if self._cf.ingress(account, tunnel.id) != wanted:
                raise CloudflareError("set ingress: Cloudflare returns another configuration")

    def _dns(self, obj: Object, tunnel: Tunnel) -> None:
        zone, hostname = obj["status"]["zoneId"], obj["spec"]["route"]["hostname"]
        wanted = {
            "type": "CNAME", "name": hostname, "content": dns_target(tunnel.id),
            "proxied": True, "comment": _marker(obj),
        }
        records = self._cf.dns_records(zone, hostname)
        if any(not _ours(obj, tunnel.id, record) for record in records):
            raise RefusedError("DnsConflict", f"{hostname} has a DNS record of somebody else")
        if len(records) > 1:
            raise RefusedError("DnsConflict", f"{hostname} has {len(records)} DNS records")
        if not records:
            self._announce_create(obj)
            record = self._cf.create_dns_record(zone, {**wanted, "ttl": 1})
        elif any(getattr(records[0], key) != value for key, value in wanted.items()):
            logger.warning("Correcting the DNS record of %s", hostname)
            record = self._cf.update_dns_record(zone, records[0].id, wanted)
        else:
            record = records[0]
        if obj["status"].get("dnsRecordId") != record.id or obj["status"].get("createRequestedAt"):
            self._set_status(obj, {"dnsRecordId": record.id, "createRequestedAt": None})

    def _remove(self, obj: Object) -> None:
        """Looks things up by name, so it also finds what no status mentions."""
        status, name = obj["status"], route_name(obj)
        account, zone = status["accountId"], status["zoneId"]
        tunnels = {t.id for t in self._cf.find_tunnels(account, name)}
        known = status.get("tunnelId")
        if known and known not in tunnels:
            tunnel = self._cf.get_tunnel(account, known)
            if tunnel is not None:
                raise CleanupPendingError(
                    f"tunnel {known} is now named {tunnel.name}; delete it by hand", 300
                )
        for record in self._cf.dns_records(zone, obj["spec"]["route"]["hostname"]):
            if any(_ours(obj, tunnel_id, record) for tunnel_id in tunnels | {known or ""}):
                self._cf.delete_dns_record(zone, record.id)
            else:
                logger.warning("Left alone: DNS record %s of somebody else", record.id)
        for tunnel_id in sorted(tunnels):
            self._cf.delete_tunnel(account, tunnel_id)
            logger.info("Deleted tunnel %s", name)
        if _unsettled(obj):
            raise CleanupPendingError("a create without an answer may still show up")

    def _read(self, namespace: str, name: str, uid: str) -> Object | None:
        try:
            obj: Object = self._k8s.get_namespaced_custom_object(
                **self._collection, namespace=namespace, name=name
            )
        except k8s_client.ApiException as exc:
            if exc.status == 404:
                return None
            raise
        obj.setdefault("status", {})
        return obj if obj["metadata"]["uid"] == uid else None

    def _set_status(self, obj: Object, fields: dict[str, Any]) -> None:
        meta = obj["metadata"]
        self._k8s.patch_namespaced_custom_object_status(
            **self._collection, namespace=meta["namespace"], name=meta["name"],
            body={"metadata": {"uid": meta["uid"]}, "status": fields},
        )
        obj["status"].update(fields)


def _ours(obj: Object, tunnel_id: str, record: DnsRecord) -> bool:
    points_to_us = record.type == "CNAME" and record.content == dns_target(tunnel_id)
    return points_to_us or record.comment == _marker(obj)


def _unsettled(obj: Object) -> bool:
    age = seconds_since(obj["status"].get("createRequestedAt"))
    return age is not None and age < SETTLE_SECONDS


def _older(tunnel: Tunnel, seconds: float) -> bool:
    age = seconds_since(tunnel.created_at.isoformat() if tunnel.created_at else None)
    return age is not None and age > seconds


def _recently_checked(obj: Object) -> bool:
    status = obj["status"]
    age = seconds_since(status.get("lastCheckTime"))
    return status.get("phase") != "Pending" and age is not None and age < CHECK_SECONDS


def _conditions(obj: Object, **wanted: tuple[bool, str, str]) -> list[dict[str, Any]]:
    result = []
    for kind, (true, reason, message) in wanted.items():
        old = condition(obj["status"], kind)
        value = "True" if true else "False"
        changed = old.get("status") != value
        result.append({
            "type": kind, "status": value, "reason": reason, "message": message,
            "lastTransitionTime": _now() if changed else old["lastTransitionTime"],
        })
    return result


def _provisioned(obj: Object, tunnel: Tunnel) -> dict[str, Any]:
    return {
        "phase": "Connected" if tunnel.connected else "Provisioned",
        "lastCheckTime": _now(),
        "conditions": _conditions(
            obj,
            Provisioned=(True, "ReadBack", "tunnel, ingress and DNS are as wanted"),
            Connected=(tunnel.connected, "TunnelStatus", f"Cloudflare reports {tunnel.status}"),
        ),
    }


def _failed(obj: Object, phase: str, reason: str, message: str) -> dict[str, Any]:
    return {
        "phase": phase,
        "lastCheckTime": _now(),
        "conditions": _conditions(
            obj,
            Provisioned=(False, reason, message),
            Connected=(False, reason, "the route is not provisioned"),
        ),
    }

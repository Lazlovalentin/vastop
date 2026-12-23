"""HTTPS service that gives a rental the connector token of its own tunnel.

``python -m vastai_operator.cloudflare.broker``, a process of its own with its
own ServiceAccount and its own Cloudflare API token: no Vast.ai key, no kopf
handlers, no access to Secrets.

    POST /v1/connector/start  {"workerId", "launchId"}  over mTLS
    200                       {"tunnelId", "token"}

``workerId`` is the name of the VastEnrollment, ``launchId`` a new random UUID for
every call. The client certificate says which rental asks, the VastEnrollment
whether it is still active and has no newer certificate, the VastTunnel which
tunnel it has. That object lives in the namespace of the workload, so the tunnel
must also carry the name of the rental's route at Cloudflare. The token is read
from Cloudflare for every call and stored nowhere.

A launch ID is spent by creating a VastConnectorLaunch with a name made from it.
The API server refuses the second one, so replicas and restarts do not matter,
and this process can neither change nor delete one. It is created after the token
was read and before it is sent: a failure at Cloudflare spends nothing, and a
token never leaves without a record. If the answer is lost, the ID stays spent and
the worker calls again with a new one, as it does for a restart of cloudflared.

Answers: 200; 202 the tunnel is not ready; 429 too many starts; 502, 503 and 504 a
failure on our side; each with ``Retry-After``. Any other 4xx is final for the
request. Logs name workers, launches and rentals, never a token.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

from cryptography import x509
from kubernetes import client as k8s_client
from kubernetes import config

from .. import enrollment
from ..config import CONFIG, OperatorConfig
from ..enrollment_service import (
    LAUNCH_LABEL,
    Answer,
    Files,
    Handler,
    Server,
    certificate_digest,
    is_latest_certificate,
    strings,
)
from ..timeutils import seconds_since
from .api import CloudflareApi, CloudflareError, NoAnswerInTimeError, RateLimitedError
from .routes import PLURAL, active, tunnel_spec
from .tunnels import route_name

logger = logging.getLogger(__name__)

PORT = 8443
FILES = Files(
    Path("/etc/broker/tls/tls.crt"), Path("/etc/broker/tls/tls.key"),
    Path("/etc/broker/trust/ca.crt"),
)
LAUNCHES = "vastconnectorlaunches"
CLOUDFLARE_TIMEOUT_SECONDS = 8.0  # for each of the two calls
# Between two questions to Cloudflare for the same rental, in one replica.
SPACING_SECONDS = 5.0
# Tokens per rental: seconds and how many. cloudflared reconnects by itself, so
# only a start of the process needs one. The second also bounds the records.
LIMITS = ((600, 5), (86400, 50))
_WORKER_ID = re.compile(r"[0-9a-f]{12}")
_LAUNCH_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
_READY = ("Provisioned", "Connected")

Object = dict[str, Any]


class Broker:
    """The rules, without HTTP. ``k8s`` is a CustomObjectsApi."""

    def __init__(
        self, k8s: Any, cloudflare: CloudflareApi, settings: OperatorConfig = CONFIG,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._k8s = k8s
        self._cf = cloudflare
        self._settings = settings
        self._clock = clock
        self._records = enrollment.collection()
        self._launches = {**self._records, "plural": LAUNCHES}
        self._lock = threading.Lock()
        self._asked: dict[int, float] = {}

    def start(self, certificate: bytes, worker_id: str, launch_id: str) -> dict[str, str]:
        """``certificate`` is the DER of the client certificate that TLS verified."""
        identity = *self._identity(certificate), certificate_digest(certificate)
        rental = identity[0]
        if not _LAUNCH_ID.fullmatch(launch_id):
            raise Answer(400, "launchId must be a lowercase UUID")
        record = self._record(worker_id, *identity)
        account, tunnel_id = self._tunnel(record)
        name = f"{worker_id}-{launch_id}"
        issued = self._issued(worker_id)
        if name in issued:
            raise _spent()
        _check_limits(issued, 1)
        self._space_out(rental)
        token = self._token(record, account, tunnel_id)
        self._spend(name, launch_id, record, tunnel_id)
        # Two replicas may both have seen room for one more.
        _check_limits(self._issued(worker_id), 0)
        # Cloudflare took its time; meanwhile the rental may have been given up.
        if self._tunnel(self._record(worker_id, *identity)) != (account, tunnel_id):
            raise Answer(503, "the tunnel changed meanwhile", 5)
        logger.info(
            "Worker %s: gave the connector token of tunnel %s to launch %s of rental %s",
            worker_id, tunnel_id, launch_id, rental,
        )
        return {"tunnelId": tunnel_id, "token": token}

    def _identity(self, certificate: bytes) -> tuple[int, int]:
        """Rental and generation. TLS has checked chain, purpose and dates, but not
        again when it resumed a session."""
        if not certificate:
            raise Answer(401, "needs the client certificate of a worker")
        parsed = x509.load_der_x509_certificate(certificate)
        if parsed.not_valid_after_utc <= dt.datetime.now(dt.UTC):
            raise Answer(401, "the client certificate has expired")
        try:
            names = list(
                parsed.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            )
        except x509.ExtensionNotFound:
            names = []
        domain = re.escape(self._settings.enrollment_trust_domain)
        uri = names[0].value if len(names) == 1 else None
        found = re.fullmatch(
            rf"spiffe://{domain}/worker/([1-9][0-9]*)/([1-9][0-9]*)",
            uri if isinstance(uri, str) else "", re.ASCII,
        )
        if not found:
            raise Answer(403, "the client certificate is not one of a worker")
        return int(found[1]), int(found[2])

    def _read(self, collection: Object, name: str) -> Object | None:
        try:
            found: Object = self._k8s.get_namespaced_custom_object(**collection, name=name)
        except k8s_client.ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return found

    def _record(self, worker_id: str, rental: int, generation: int, digest: str) -> Object:
        known = _WORKER_ID.fullmatch(worker_id)
        record = self._read(self._records, worker_id) if known else None
        spec = (record or {}).get("spec", {})
        if record is None or (spec.get("rentalId"), spec["generation"]) != (rental, generation):
            raise Answer(403, "the certificate does not belong to this worker")
        if not is_latest_certificate(record, digest):
            raise Answer(401, "not the latest certificate of this worker")
        if not active(record) or record["metadata"].get("deletionTimestamp"):
            raise Answer(403, "the rental is not active or has no route")
        return record

    def _tunnel(self, record: Object) -> tuple[str, str]:
        """Account and tunnel, as the tunnel controller stored them."""
        namespace = record["spec"]["instance"]["namespace"]
        collection = {**self._records, "namespace": namespace, "plural": PLURAL}
        obj = self._read(collection, record["metadata"]["name"])
        if obj is None:
            raise Answer(202, "the tunnel is not ready yet", 5)
        if obj["spec"] != tunnel_spec(record):
            logger.error("Worker %s: its VastTunnel was changed", record["metadata"]["name"])
            raise Answer(403, "the tunnel does not belong to this worker")
        status = obj.get("status") or {}
        if obj["metadata"].get("deletionTimestamp") or status.get("phase") == "Revoking":
            raise Answer(403, "the tunnel is being removed")
        if status.get("phase") not in _READY:
            raise Answer(202, "the tunnel is not ready yet", 5)
        account, tunnel_id = status["accountId"], str(UUID(status["tunnelId"]))
        if not _ACCOUNT_ID.fullmatch(account):
            raise ValueError("accountId")
        return account, tunnel_id

    def _issued(self, worker_id: str) -> dict[str, float]:
        """Age in seconds of every launch of this worker, by name."""
        listing = self._k8s.list_namespaced_custom_object(
            **self._launches, label_selector=f"{LAUNCH_LABEL}={worker_id}"
        )
        metas = [item["metadata"] for item in listing["items"]]
        return {m["name"]: seconds_since(m["creationTimestamp"]) or 0.0 for m in metas}

    def _space_out(self, rental: int) -> None:
        """A failed call leaves no record, so the limits above do not see it."""
        now = self._clock()
        with self._lock:
            wait = self._asked.get(rental, float("-inf")) + SPACING_SECONDS - now
            if wait <= 0:
                self._asked = {
                    r: t for r, t in self._asked.items() if now - t < SPACING_SECONDS
                } | {rental: now}
        if wait > 0:
            raise Answer(429, "too many starts", _whole(wait))

    def _token(self, record: Object, account: str, tunnel_id: str) -> str:
        rental = record["spec"]["rentalId"]
        try:
            tunnel = self._cf.get_tunnel(account, tunnel_id)
            if tunnel and tunnel.name == route_name(record):
                return self._cf.connector_token(account, tunnel_id).value
            logger.error("Rental %s: tunnel %s is not the one of its route", rental, tunnel_id)
            answer = Answer(403, "the tunnel does not belong to this worker")
        except CloudflareError as exc:
            logger.error("Rental %s: %s", rental, exc)
            if isinstance(exc, RateLimitedError):
                answer = Answer(503, "Cloudflare limits our calls", _whole(exc.retry_after))
            elif isinstance(exc, NoAnswerInTimeError):
                answer = Answer(504, "Cloudflare did not answer in time", 15)
            else:
                answer = Answer(502, "Cloudflare did not give the token", 60)
        raise answer

    def _spend(self, name: str, launch_id: str, record: Object, tunnel_id: str) -> None:
        meta, spec = record["metadata"], record["spec"]
        group_version = f"{self._records['group']}/{self._records['version']}"
        body = {
            "apiVersion": group_version,
            "kind": "VastConnectorLaunch",
            "metadata": {
                "name": name,
                "labels": {LAUNCH_LABEL: meta["name"]},
                # Removed by Kubernetes together with the record of the rental.
                "ownerReferences": [{
                    "apiVersion": group_version, "kind": "VastEnrollment",
                    "name": meta["name"], "uid": meta["uid"],
                }],
            },
            "spec": {
                "launchId": launch_id, "rentalId": spec["rentalId"],
                "generation": spec["generation"], "tunnelId": tunnel_id,
            },
        }
        try:
            self._k8s.create_namespaced_custom_object(**self._launches, body=body)
        except k8s_client.ApiException as exc:
            if exc.status == 409:
                raise _spent() from None
            raise


def _spent() -> Answer:
    return Answer(409, "this launchId was used before; call with a new one")


def _check_limits(issued: dict[str, float], more: int) -> None:
    for seconds, limit in LIMITS:
        ages = sorted(age for age in issued.values() if age < seconds)
        if len(ages) + more > limit:
            # There is room again when the oldest one in the way leaves the window.
            raise Answer(429, "too many starts", _whole(seconds - ages[limit - 1]))


def _whole(seconds: float) -> int:
    return max(int(seconds) + 1, 1)


class BrokerHandler(Handler):
    def calls(self) -> dict[str, Callable[[dict[str, Any]], dict[str, str]]]:
        return {"/v1/connector/start": self._start}

    def _start(self, body: dict[str, Any]) -> dict[str, str]:
        worker_id, launch_id = strings(body, "workerId", "launchId")
        broker: Broker = self.server.service
        return broker.start(self.peer_certificate(), worker_id, launch_id)


def read_only() -> None:
    """Cloudflare has no permission that only reads a connector token."""
    raise PermissionError("the broker must not change anything at Cloudflare")


def main(files: Files = FILES, port: int = PORT) -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    token = os.getenv(CONFIG.cloudflare_token_env)
    if not CONFIG.enrollment_trust_domain or not token:
        raise SystemExit(
            f"VAST_ENROLLMENT_TRUST_DOMAIN and {CONFIG.cloudflare_token_env} are required"
        )
    k8s_config: Any = config  # the kubernetes package has no type hints
    k8s_config.load_incluster_config()
    cloudflare = CloudflareApi(
        token, CONFIG.cloudflare_api_url, read_only, timeout=CLOUDFLARE_TIMEOUT_SECONDS
    )
    broker = Broker(k8s_client.CustomObjectsApi(), cloudflare)
    server = Server(("", port), broker, files, BrokerHandler)
    logger.info("Serving connector tokens on port %s", port)
    server.serve_forever()


if __name__ == "__main__":
    main()

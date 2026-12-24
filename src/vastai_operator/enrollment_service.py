"""HTTPS service that gives a rental its client certificate.

``python -m vastai_operator.enrollment_service``, a process of its own with its
own ServiceAccount: no Vast.ai key, no kopf handlers, no access to Secrets. It
reads VastEnrollments, writes their status and creates CertificateRequests.

    POST /v1/identity  {"launchId", "token"}          the URI to put into the CSR
    POST /v1/enroll    {"launchId", "token", "csr"}   first certificate
    POST /v1/renew     {"launchId", "csr"}            next one, over mTLS
    POST /v1/ticket-keys  {"launchId"}                the keys of the Gateway, over mTLS

A credential (the token, or the latest certificate) is good for one CSR. The
claim is a compare-and-swap on the record, so of two different requests one
wins, and the same request can be repeated until its answer has arrived. No
state is kept here: replicas and restarts do not matter.

Answers: 200; 202 not ready, repeat the same request after ``Retry-After``;
503 the same after a failure on our side; 4xx final. Logs name launches and
rentals, never tokens, CSRs or certificates.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from kubernetes import client as k8s_client
from kubernetes import config

from . import enrollment, ticket_keys
from .config import CONFIG, OperatorConfig
from .worker_cert import CertificateProblem, check_issued, load_csr

logger = logging.getLogger(__name__)

PORT = 8443
MAX_BODY_BYTES = 16 * 1024
MAX_CONNECTIONS = 64
REQUEST_SECONDS = 30.0  # for one connection, handshake included
CLAIM_ATTEMPTS = 5
LAUNCH_LABEL = "vast.ai/launch-id"
BOOTSTRAP = "bootstrap"
_LAUNCH_ID_RE = re.compile(r"[0-9a-f]{12}")


class Answer(Exception):
    """Ends a request with something other than 200."""

    def __init__(self, code: int, message: str, retry_after: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


def _pending(message: str, seconds: int) -> Answer:
    return Answer(202, message, seconds)


def _unavailable(message: str) -> Answer:
    return Answer(503, message, 15)


@dataclass(frozen=True)
class Files:
    certificate: Path = Path("/etc/enrollment/tls/tls.crt")
    key: Path = Path("/etc/enrollment/tls/tls.key")
    # CAs of worker certificates; two of them during a CA rotation.
    worker_ca: Path = Path("/etc/enrollment/trust/ca.crt")
    # Public keys of the Gateway. Read only when CONFIG has the ticket issuer.
    ticket_keys: Path = Path("/etc/enrollment/ticket-keys/jwks.json")


@dataclass(frozen=True)
class Claim:
    """A record whose current request belongs to this credential and CSR."""

    record: dict[str, Any]
    identity: str
    csr: x509.CertificateSigningRequest

    @property
    def request_name(self) -> str:
        """Fixed by the CSR, so that a repeated create finds the first one. The
        approval policy compares the ids in it with the URI of the CSR."""
        spec = self.record["spec"]
        suffix = _csr_digest(self.csr)[:16]
        return f"gpu-{spec['rentalId']}-{spec['generation']}-{suffix}"


def _csr_digest(csr: x509.CertificateSigningRequest) -> str:
    return hashlib.sha256(csr.public_bytes(Encoding.DER)).hexdigest()


def certificate_digest(der: bytes) -> str:
    """How the record of a launch names a certificate."""
    return hashlib.sha256(der).hexdigest()


def is_latest_certificate(record: dict[str, Any], digest: str) -> bool:
    """The latest certificate, or the one before it: the worker may not have got the answer."""
    status = record.get("status") or {}
    return digest in (
        (status.get("certificate") or {}).get("sha256"),
        (status.get("request") or {}).get("credential"),
    )


class Enrollment:
    """The rules, without HTTP. ``api`` is a CustomObjectsApi."""

    def __init__(
        self, api: Any, worker_ca: Path, settings: OperatorConfig = CONFIG,
        ticket_keys: Path = Files.ticket_keys,
    ) -> None:
        self._api = api
        self._worker_ca = worker_ca
        self._settings = settings
        self._ticket_keys = ticket_keys
        self.ticket_issuer = settings.ticket_issuer
        self._records = enrollment.collection()
        self._requests = {
            **self._records, "group": "cert-manager.io", "version": "v1",
            "plural": "certificaterequests",
        }

    def identity(self, launch_id: str, token: str) -> str:
        return self._identity(self._bootstrap_record(launch_id, token))

    def enroll(self, launch_id: str, token: str, csr: str) -> str:
        return self._issue(lambda: self._bootstrap_record(launch_id, token), BOOTSTRAP, csr)

    def renew(self, launch_id: str, certificate: bytes, csr: str) -> str:
        """``certificate`` is the DER of the client certificate that TLS verified."""
        credential = certificate_digest(certificate)
        old_key = x509.load_der_x509_certificate(certificate).public_key()
        return self._issue(
            lambda: self._certificate_record(launch_id, credential), credential, csr, old_key
        )

    def ticket_keys(self, launch_id: str, certificate: bytes) -> dict[str, str]:
        """For an active rental only, like a renewal.

        The keys are no secret. But nobody else needs them, a rental without a
        certificate takes no work, and so the open port shows strangers neither
        the keys nor when they change.
        """
        self._certificate_record(launch_id, certificate_digest(certificate))
        try:
            return {"issuer": self.ticket_issuer, "jwks": ticket_keys.read(self._ticket_keys)}
        except ticket_keys.KeySetProblem as exc:
            # Not the set before it: agents keep theirs, and a repair is not hidden.
            logger.error("The ticket keys are not served: %s", exc)
            raise _unavailable("the ticket keys are not usable") from exc

    def _read(self, launch_id: str) -> dict[str, Any] | None:
        if not _LAUNCH_ID_RE.fullmatch(launch_id):
            return None
        try:
            found: dict[str, Any] = self._api.get_namespaced_custom_object(
                **self._records, name=launch_id
            )
        except k8s_client.ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return found

    def _bootstrap_record(self, launch_id: str, token: str) -> dict[str, Any]:
        record = self._read(launch_id)
        expected = record["spec"]["tokenDigest"] if record else ""
        if record is None or not hmac.compare_digest(enrollment.token_digest(token), expected):
            raise Answer(401, "unknown launch or token")
        if enrollment.expired(record["spec"]):
            raise Answer(403, "the token has expired")
        return self._usable(record)

    def _certificate_record(self, launch_id: str, credential: str) -> dict[str, Any]:
        """The latest certificate, or the one before it whose renewal is under way."""
        record = self._read(launch_id)
        if record is None or not is_latest_certificate(record, credential):
            raise Answer(401, "not the latest certificate of this launch")
        return self._usable(record)

    @staticmethod
    def _usable(record: dict[str, Any]) -> dict[str, Any]:
        spec = record["spec"]
        if spec.get("revokedAt") or record["metadata"].get("deletionTimestamp"):
            raise Answer(403, "the identity is revoked")
        if not spec.get("rentalId"):
            raise _pending("the rental is not confirmed yet", 15)
        return record

    def _identity(self, record: dict[str, Any]) -> str:
        spec = record["spec"]
        domain = self._settings.enrollment_trust_domain
        return f"spiffe://{domain}/worker/{spec['rentalId']}/{spec['generation']}"

    def _issue(
        self, authorize: Callable[[], dict[str, Any]], credential: str, pem: str,
        old_key: Any = None,
    ) -> str:
        record = authorize()
        identity = self._identity(record)
        try:
            csr = load_csr(pem, identity)
        except CertificateProblem as exc:
            raise Answer(422, str(exc)) from exc
        if old_key is not None and csr.public_key() == old_key:
            raise Answer(422, "a renewal needs a new key")
        claim = Claim(self._claim(authorize, credential, _csr_digest(csr)), identity, csr)
        certificate = self._certificate(claim)
        self._remember(claim, certificate)
        self._remove_old_requests(claim)
        return certificate.public_bytes(Encoding.PEM).decode()

    def _claim(
        self, authorize: Callable[[], dict[str, Any]], credential: str, digest: str
    ) -> dict[str, Any]:
        """Spend the credential on this CSR, once, whoever asks at the same time."""
        for _ in range(CLAIM_ATTEMPTS):
            record = authorize()  # read again: it may be claimed or revoked by now
            status = record.get("status") or {}
            request = status.get("request")
            if request and request["credential"] == credential:
                if request["csr"] != digest:
                    raise Answer(409, "already used with another CSR")
                return record
            if credential == BOOTSTRAP and request:
                raise Answer(403, "the token was already used")
            updated = self._patch_status(record, {"request": {
                "credential": credential, "csr": digest, "claimedAt": _now().isoformat(),
            }})
            if updated is not None:
                logger.info("Launch %s: accepted a CSR", record["metadata"]["name"])
                return updated
        raise _unavailable("the record keeps changing")

    def _patch_status(
        self, record: dict[str, Any], fields: dict[str, Any]
    ) -> dict[str, Any] | None:
        """None when the record changed since it was read, for example revoked."""
        meta = record["metadata"]
        body = {
            "metadata": {"uid": meta["uid"], "resourceVersion": meta["resourceVersion"]},
            "status": fields,
        }
        try:
            updated: dict[str, Any] = self._api.patch_namespaced_custom_object_status(
                **self._records, name=meta["name"], body=body
            )
        except k8s_client.ApiException as exc:
            if exc.status in (404, 409):
                return None
            raise
        return updated

    def _certificate(self, claim: Claim) -> x509.Certificate:
        name, launch_id = claim.request_name, claim.record["metadata"]["name"]
        status = self._certificate_request(claim).get("status") or {}
        conditions = status.get("conditions") or []
        true = {c["type"] for c in conditions if c["status"] == "True"}
        if true & {"Denied", "InvalidRequest"}:
            logger.error("Launch %s: CertificateRequest %s was denied", launch_id, name)
            raise Answer(403, "the certificate request was denied")
        if any(c["type"] == "Ready" and c.get("reason") == "Failed" for c in conditions):
            # Final for this request, not for the CSR: the next call sends it again.
            logger.error("Launch %s: CertificateRequest %s failed", launch_id, name)
            self._delete_request(name)
            raise _unavailable("the certificate could not be issued")
        if not (true >= {"Approved", "Ready"} and status.get("certificate")):
            raise _pending("the certificate is being issued", 3)
        try:
            return check_issued(
                base64.b64decode(status["certificate"]), claim.csr, claim.identity,
                x509.load_pem_x509_certificates(self._worker_ca.read_bytes()), _now(),
            )
        except CertificateProblem as exc:
            logger.error("Launch %s: certificate of %s refused: %s", launch_id, name, exc)
            raise _unavailable("the issued certificate is not usable") from exc

    def _certificate_request(self, claim: Claim) -> dict[str, Any]:
        found: dict[str, Any]
        try:
            found = self._api.get_namespaced_custom_object(
                **self._requests, name=claim.request_name
            )
        except k8s_client.ApiException as exc:
            if exc.status != 404:
                raise
        else:
            return found
        try:
            found = self._api.create_namespaced_custom_object(
                **self._requests, body=self._request_body(claim)
            )
        except k8s_client.ApiException as exc:
            if exc.status == 409:  # the same request on another connection
                raise _pending("the certificate is being issued", 3) from exc
            raise
        return found

    def _request_body(self, claim: Claim) -> dict[str, Any]:
        """Exactly what the admission and approval policies of the issuer accept."""
        meta, records = claim.record["metadata"], self._records
        return {
            "apiVersion": "cert-manager.io/v1",
            "kind": "CertificateRequest",
            "metadata": {
                "name": claim.request_name,
                "labels": {LAUNCH_LABEL: meta["name"]},
                # Removed by Kubernetes together with the record.
                "ownerReferences": [{
                    "apiVersion": f"{records['group']}/{records['version']}",
                    "kind": "VastEnrollment", "name": meta["name"], "uid": meta["uid"],
                }],
            },
            "spec": {
                "request": base64.b64encode(claim.csr.public_bytes(Encoding.PEM)).decode(),
                "issuerRef": {
                    "group": "cert-manager.io", "kind": "Issuer",
                    "name": self._settings.enrollment_issuer,
                },
                "duration": "24h",
                "usages": ["client auth", "digital signature"],
            },
        }

    def _delete_request(self, name: str) -> None:
        try:
            self._api.delete_namespaced_custom_object(**self._requests, name=name)
        except k8s_client.ApiException as exc:
            if exc.status != 404:
                raise

    def _remember(self, claim: Claim, certificate: x509.Certificate) -> None:
        """Before the certificate leaves: this write fails if it was revoked."""
        issued = {
            "identity": claim.identity,
            "sha256": certificate_digest(certificate.public_bytes(Encoding.DER)),
            "notAfter": certificate.not_valid_after_utc.isoformat(),
        }
        if (claim.record.get("status") or {}).get("certificate") == issued:
            return
        if self._patch_status(claim.record, {"certificate": issued}) is None:
            raise _pending("the record changed meanwhile", 1)
        logger.info(
            "Launch %s: issued a certificate for rental %s until %s",
            claim.record["metadata"]["name"], claim.record["spec"]["rentalId"],
            issued["notAfter"],
        )

    def _remove_old_requests(self, claim: Claim) -> None:
        launch_id = claim.record["metadata"]["name"]
        try:
            listing = self._api.list_namespaced_custom_object(
                **self._requests, label_selector=f"{LAUNCH_LABEL}={launch_id}"
            )
            for item in listing["items"]:
                if item["metadata"]["name"] != claim.request_name:
                    self._delete_request(item["metadata"]["name"])
        except Exception as exc:  # the certificate is issued; the next renewal cleans up
            logger.warning("Launch %s: old requests stay: %s", launch_id, type(exc).__name__)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class _Tls:
    """The server's TLS context, built again when a mounted file has changed."""

    def __init__(self, files: Files) -> None:
        self._files = files
        self._seen: tuple[bytes, ...] = ()
        self._context = self._build()

    def _build(self) -> ssl.SSLContext:
        files = self._files
        self._seen = self._contents()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(files.certificate, files.key)
        # A client certificate is optional (enroll has none yet), but one that
        # is sent must be valid: OpenSSL checks chain, dates and purpose.
        context.verify_mode = ssl.CERT_OPTIONAL
        context.load_verify_locations(files.worker_ca)
        return context

    def _contents(self) -> tuple[bytes, ...]:
        files = self._files
        return tuple(p.read_bytes() for p in (files.certificate, files.key, files.worker_ca))

    def context(self) -> ssl.SSLContext:
        try:
            if self._contents() != self._seen:
                self._context = self._build()
                logger.info("Loaded changed TLS files")
        except (OSError, ssl.SSLError) as exc:
            logger.error("Keeping the earlier TLS files: %s", type(exc).__name__)
        return self._context


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], service: Any, files: Files,
        handler: type[Handler] | None = None,
    ) -> None:
        self.service = service
        self._tls = _Tls(files)
        self._free = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(address, handler or EnrollmentHandler)

    def get_request(self) -> tuple[socket.socket, Any]:
        connection, address = super().get_request()
        # The handshake happens on the first read, in the thread of the
        # connection: a slow client must not hold up the others.
        return self._tls.context().wrap_socket(
            connection, server_side=True, do_handshake_on_connect=False
        ), address

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._free.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        timer = threading.Timer(REQUEST_SECONDS, _abort, (request,))
        timer.daemon = True
        timer.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            timer.cancel()
            self._free.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.debug("Connection ended early")


def _abort(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError as exc:
        logger.debug("Connection was already closed: %s", exc)


class Handler(BaseHTTPRequestHandler):
    """POST calls with a JSON object each way. The token broker uses it as well."""

    server: Server
    timeout = 10

    def log_message(self, format: str, *args: Any) -> None:
        """Requests are not logged: a client controls every part of them."""

    def calls(self) -> dict[str, Callable[[dict[str, Any]], dict[str, str]]]:
        raise NotImplementedError

    def peer_certificate(self) -> bytes:
        """DER of the client certificate that TLS verified, empty without one."""
        connection: Any = self.connection
        return connection.getpeercert(binary_form=True) or b""

    def do_GET(self) -> None:
        self._send(*((200, {"status": "ok"}) if self.path == "/healthz" else _NOT_FOUND))

    def do_POST(self) -> None:
        call = self.calls().get(self.path)
        if call is None:
            self._send(*_NOT_FOUND)
            return
        try:
            self._send(200, call(self._body()))
        except Answer as answer:
            self._send(answer.code, {"message": str(answer)}, answer.retry_after)
        except k8s_client.ApiException as exc:
            logger.error("Kubernetes answered %s", exc.status)
            self._send(503, {"message": "try again later"}, 15)
        except Exception as exc:
            logger.error("Request failed: %s", type(exc).__name__)
            self._send(503, {"message": "try again later"}, 15)

    def _body(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length") or ""
        if not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > MAX_BODY_BYTES:
            raise Answer(413, "the body needs a length of at most 16 KiB")
        try:
            body = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError) as exc:
            raise Answer(400, "the body is not JSON") from exc
        if not isinstance(body, dict):
            raise Answer(400, "the body is not a JSON object")
        return body

    def _send(self, code: int, body: dict[str, str], retry_after: int = 0) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(data)


_NOT_FOUND = (404, {"message": "not found"})


def strings(body: dict[str, Any], *names: str) -> list[str]:
    values = [body.get(name) for name in names]
    found = [value for value in values if isinstance(value, str) and value.isascii()]
    if len(found) != len(names):
        raise Answer(400, f"needs the strings {', '.join(names)}")
    return found


class EnrollmentHandler(Handler):
    def calls(self) -> dict[str, Callable[[dict[str, Any]], dict[str, str]]]:
        return {
            "/v1/identity": self._identity, "/v1/enroll": self._enroll, "/v1/renew": self._renew,
            "/v1/ticket-keys": self._ticket_keys,
        }

    def _identity(self, body: dict[str, str]) -> dict[str, str]:
        launch_id, token = strings(body, "launchId", "token")
        return {"identity": self.server.service.identity(launch_id, token)}

    def _enroll(self, body: dict[str, str]) -> dict[str, str]:
        launch_id, token, csr = strings(body, "launchId", "token", "csr")
        return {"certificate": self.server.service.enroll(launch_id, token, csr)}

    def _renew(self, body: dict[str, str]) -> dict[str, str]:
        launch_id, csr = strings(body, "launchId", "csr")
        return {"certificate": self.server.service.renew(launch_id, self._certificate(), csr)}

    def _ticket_keys(self, body: dict[str, str]) -> dict[str, str]:
        if not self.server.service.ticket_issuer:
            raise Answer(404, "not found")
        (launch_id,) = strings(body, "launchId")
        keys: dict[str, str] = self.server.service.ticket_keys(launch_id, self._certificate())
        return keys

    def _certificate(self) -> bytes:
        certificate = self.peer_certificate()
        if not certificate:
            raise Answer(401, "this call needs the current client certificate")
        return certificate


def main(files: Files | None = None, port: int = PORT) -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if not CONFIG.enrollment_trust_domain:
        raise SystemExit("VAST_ENROLLMENT_TRUST_DOMAIN is not set")
    k8s_config: Any = config  # the kubernetes package has no type hints
    k8s_config.load_incluster_config()
    files = files or Files()
    service = Enrollment(
        k8s_client.CustomObjectsApi(), files.worker_ca, ticket_keys=files.ticket_keys
    )
    server = Server(("", port), service, files)
    logger.info("Serving enrollment on port %s", port)
    server.serve_forever()


if __name__ == "__main__":
    main()

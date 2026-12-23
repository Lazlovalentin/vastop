"""The enrollment service over real HTTPS, against an in-memory cert-manager."""

from __future__ import annotations

import dataclasses
import datetime as dt
import http.client
import json
import logging
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID
from kubernetes.client import ApiException

from tests.pki import (
    DOMAIN,
    ENROLLMENTS,
    PEM,
    REQUESTS,
    Ca,
    Key,
    PkiK8s,
    make_csr,
    new_key,
    now,
    uri,
    write_key,
    write_server_certificate,
)
from vastai_operator import enrollment, enrollment_service, worker_cert
from vastai_operator.config import CONFIG
from vastai_operator.enrollment_service import Enrollment, Files, Server

LAUNCH, TOKEN, RENTAL = "0a1b2c3d4e5f", "t" * 64, 4711
PAST = "2026-01-01T00:00:00+00:00"
Reply = tuple[int, dict[str, Any], dict[str, str]]
HANDSHAKE_FAILED = (ssl.SSLError, ConnectionError, http.client.HTTPException)


@dataclasses.dataclass
class Worker:
    """What the agent of one rental has on its disk."""

    key: Key
    certificate: str
    csr: str


class Service:
    def __init__(self, folder: Path, k8s: PkiK8s | None = None) -> None:
        self.folder = folder
        self.k8s = k8s or PkiK8s(Ca())
        self.ca, self.server_ca = self.k8s.ca, Ca("server-ca")
        write_server_certificate(folder, self.server_ca)
        (folder / "ca.crt").write_bytes(self.ca.pem)
        (folder / "server-ca.crt").write_bytes(self.server_ca.pem)
        self.settings = dataclasses.replace(CONFIG, enrollment_trust_domain=DOMAIN)
        self.server = self.start()

    @property
    def files(self) -> Files:
        return Files(*(self.folder / name for name in ("tls.crt", "tls.key", "ca.crt")))

    def start(self) -> Server:
        """Another replica, or the same one after a restart: nothing is kept."""
        rules = Enrollment(self.k8s, self.files.worker_ca, self.settings)
        self.server = Server(("127.0.0.1", 0), rules, self.files)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        return self.server

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def restart(self) -> None:
        self.stop()
        self.start()

    def record(self, launch_id: str = LAUNCH, **spec: Any) -> dict[str, Any]:
        full = {
            "instance": {"namespace": "prod", "name": "gpu", "uid": "uid-gpu"},
            "generation": 1, "templateHash": "hash", "rentalId": RENTAL,
            "tokenDigest": enrollment.token_digest(TOKEN),
            "expiresAt": (now() + dt.timedelta(minutes=10)).isoformat(),
        } | spec
        full = {name: value for name, value in full.items() if value is not None}
        return self.k8s.add(ENROLLMENTS, launch_id, spec=full)

    def connect(self, worker: Worker | None = None) -> http.client.HTTPSConnection:
        context = ssl.create_default_context(cafile=str(self.folder / "server-ca.crt"))
        if worker:
            write_key(self.folder / "client.key", worker.key)
            (self.folder / "client.crt").write_text(worker.certificate)
            context.load_cert_chain(self.folder / "client.crt", self.folder / "client.key")
        port = self.server.server_address[1]
        return http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)

    def post(self, path: str, body: Any, worker: Worker | None = None) -> Reply:
        connection = self.connect(worker)
        try:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            connection.request("POST", path, data)
            answer = connection.getresponse()
            return answer.status, json.loads(answer.read()), dict(answer.headers)
        finally:
            connection.close()

    def ask_identity(self, token: str = TOKEN, launch_id: str = LAUNCH) -> Reply:
        return self.post("/v1/identity", {"launchId": launch_id, "token": token})

    def enroll(self, csr: str, token: str = TOKEN, launch_id: str = LAUNCH) -> Reply:
        return self.post("/v1/enroll", {"launchId": launch_id, "token": token, "csr": csr})

    def renew(self, worker: Worker | None, csr: str, launch_id: str = LAUNCH) -> Reply:
        return self.post("/v1/renew", {"launchId": launch_id, "csr": csr}, worker)

    def worker(self) -> Worker:
        key = new_key()
        csr = make_csr(uri(RENTAL), key=key)
        self.enroll(csr)  # creates the request; the next call finds it issued
        code, answer, _ = self.enroll(csr)
        assert code == 200, answer
        return Worker(key, answer["certificate"], csr)


@pytest.fixture
def service(tmp_path: Path) -> Iterator[Service]:
    running = Service(tmp_path)
    yield running
    running.stop()


def _status(service: Service) -> dict[str, Any]:
    status: dict[str, Any] = service.k8s.objects[(ENROLLMENTS, LAUNCH)]["status"]
    return status


# ---------- the allowed way ----------


def test_identity_then_certificate(service: Service, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    service.record()
    code, answer, headers = service.ask_identity()
    assert (code, answer) == (200, {"identity": f"spiffe://{DOMAIN}/worker/{RENTAL}/1"})
    assert headers["Cache-Control"] == "no-store"
    assert not _status(service), "asking for the identity does not spend the token"

    worker = service.worker()
    cert = x509.load_pem_x509_certificate(worker.certificate.encode())
    assert cert.public_key() == worker.key.public_key()
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert list(san) == [uri(RENTAL)]

    (request,) = service.k8s.requests
    assert request["metadata"]["name"].startswith(f"gpu-{RENTAL}-1-")
    (owner,) = request["metadata"]["ownerReferences"]
    assert (owner["kind"], owner["uid"]) == ("VastEnrollment", f"uid-{LAUNCH}")
    assert _status(service)["certificate"]["identity"] == answer["identity"]
    assert TOKEN not in repr(service.k8s.objects) + caplog.text
    assert "BEGIN" not in caplog.text


def test_health_and_unknown_paths(service: Service) -> None:
    for path, code in (("/healthz", 200), ("/metrics", 404)):
        connection = service.connect()
        connection.request("GET", path)
        assert connection.getresponse().status == code
        connection.close()
    assert service.post("/v1/other", {})[0] == 404


# ---------- T04: two at once, same and changed CSR ----------


@pytest.mark.parametrize("same", [True, False], ids=["same CSR", "different CSRs"])
def test_concurrent_bootstrap(service: Service, same: bool) -> None:
    service.record()
    count = 8
    first = make_csr(uri(RENTAL))
    requests = [first if same else make_csr(uri(RENTAL)) for _ in range(count)]
    barrier = threading.Barrier(count)

    def _attempt(csr: str) -> tuple[int, str]:
        barrier.wait()
        for _ in range(50):
            code, answer, _ = service.enroll(csr)
            if code not in (202, 503):
                break
            time.sleep(0.01)
        return code, answer.get("certificate", "")

    with ThreadPoolExecutor(count) as pool:
        answers = list(pool.map(_attempt, requests))
    certificates = {certificate for _, certificate in answers if certificate}
    assert len(certificates) == 1, "one identity, one certificate"
    assert len(service.k8s.requests) == 1
    codes = sorted(code for code, _ in answers)
    assert codes == ([200] * count if same else [200] + [409] * (count - 1))


def test_lost_answer_is_repeated_also_after_a_restart(service: Service) -> None:
    service.record()
    worker = service.worker()
    service.restart()
    code, answer, _ = service.enroll(worker.csr)
    assert (code, answer["certificate"]) == (200, worker.certificate)
    assert len(service.k8s.created) == 1


def test_restart_between_claim_and_request(service: Service) -> None:
    """The process died after the claim: the same CSR continues, another does not."""
    service.record()
    csr = make_csr(uri(RENTAL))
    service.k8s.mode = "wait"
    assert service.enroll(csr)[0] == 202
    del service.k8s.objects[(REQUESTS, service.k8s.requests[0]["metadata"]["name"])]
    service.restart()
    service.k8s.mode = "issue"
    assert service.enroll(make_csr(uri(RENTAL)))[0] == 409
    assert service.enroll(csr)[0] == 202
    assert service.enroll(csr)[0] == 200


def test_changed_csr_is_refused_even_with_the_same_key(service: Service) -> None:
    service.record()
    worker = service.worker()
    again = make_csr(uri(RENTAL), key=worker.key)
    assert again != worker.csr
    assert service.enroll(again)[0] == 409
    assert len(service.k8s.created) == 1


# ---------- who may ask ----------


@pytest.mark.parametrize(
    ("launch_id", "token"),
    [(LAUNCH, "x" * 64), (LAUNCH, ""), ("f" * 12, TOKEN), ("../secrets/x", TOKEN), ("", TOKEN)],
)
def test_unknown_launch_and_wrong_token_look_the_same(
    service: Service, launch_id: str, token: str
) -> None:
    service.record()
    code, answer, _ = service.enroll(make_csr(uri(RENTAL)), token, launch_id)
    assert (code, answer) == (401, {"message": "unknown launch or token"})
    assert not _status(service)


def test_waits_until_the_rental_is_bound(service: Service) -> None:
    record = service.record(rentalId=None)
    csr = make_csr(uri(RENTAL))
    code, _, headers = service.enroll(csr)
    assert (code, headers["Retry-After"]) == (202, "15")
    assert service.ask_identity()[0] == 202
    assert not _status(service), "nothing is spent before the rental is confirmed"
    record["spec"]["rentalId"] = RENTAL
    assert service.enroll(csr)[0] == 202
    assert service.enroll(csr)[0] == 200


@pytest.mark.parametrize("expires", [PAST, "", "soon"])
def test_expired_token(service: Service, expires: str) -> None:
    service.record(expiresAt=expires)
    code, answer, _ = service.enroll(make_csr(uri(RENTAL)))
    assert (code, answer["message"]) == (403, "the token has expired")
    assert service.k8s.created == []


def test_expired_token_does_not_repeat_an_answer(service: Service) -> None:
    record = service.record()
    worker = service.worker()
    record["spec"]["expiresAt"] = PAST
    assert service.enroll(worker.csr)[0] == 403


@pytest.mark.parametrize(
    "body",
    [b"", b"{", b"[]", b"[" * 5000, b'{"launchId": 1}', b"\xff",
     b'{"launchId": "0a1b2c3d4e5f", "token": "\\ud800", "csr": ""}'],
)
def test_malformed_bodies(service: Service, body: bytes) -> None:
    service.record()
    assert service.post("/v1/enroll", body)[0] == 400


def test_body_size_is_limited(service: Service) -> None:
    connection = service.connect()
    connection.putrequest("POST", "/v1/enroll")
    connection.putheader("Content-Length", str(enrollment_service.MAX_BODY_BYTES + 1))
    connection.endheaders()
    assert connection.getresponse().status == 413
    connection.close()


# ---------- what a CSR may contain ----------

OTHER = x509.UniformResourceIdentifier("spiffe://evil.example/worker/4711/1")
BAD_CSRS: dict[str, Any] = {
    "another rental": lambda: make_csr(uri(RENTAL + 1)),
    "another generation": lambda: make_csr(uri(RENTAL, 2)),
    "another domain": lambda: make_csr(OTHER),
    "two identities": lambda: make_csr(uri(RENTAL), uri(RENTAL + 1)),
    "extra DNS name": lambda: make_csr(uri(RENTAL), x509.DNSName("gateway.example.com")),
    "no name": lambda: make_csr(),
    "subject": lambda: make_csr(uri(RENTAL), subject="admin"),
    "server auth": lambda: make_csr(
        uri(RENTAL), extensions=[x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH])]),
    "CA": lambda: make_csr(
        uri(RENTAL), extensions=[x509.BasicConstraints(ca=True, path_length=None)]),
    "extension instead of the name": lambda: make_csr(
        extensions=[x509.BasicConstraints(ca=False, path_length=None)]),
    "challenge password": lambda: make_csr(uri(RENTAL), password=b"example"),
    "RSA key": lambda: make_csr(uri(RENTAL), key=rsa.generate_private_key(65537, 2048)),
    "P-384 key": lambda: make_csr(uri(RENTAL), key=ec.generate_private_key(ec.SECP384R1())),
    "SHA-512": lambda: make_csr(uri(RENTAL), digest=hashes.SHA512()),
    "not PEM": lambda: "hello",
    "broken DER": lambda: (
        "-----BEGIN CERTIFICATE REQUEST-----\nMAA=\n-----END CERTIFICATE REQUEST-----\n"),
}


@pytest.mark.parametrize("case", BAD_CSRS)
def test_bad_csr_is_refused_and_spends_nothing(service: Service, case: str) -> None:
    service.record()
    code, answer, _ = service.enroll(BAD_CSRS[case]())
    assert code == 422, answer
    assert service.k8s.created == []
    assert not _status(service)


def test_csr_not_signed_by_its_key() -> None:
    csr = x509.load_pem_x509_csr(make_csr(uri(RENTAL)).encode())
    der = csr.public_bytes(serialization.Encoding.DER)
    # Somebody changed the request: same length, other content.
    changed = der.replace(b"/4711/1", b"/4712/1")
    assert changed != der
    forged = x509.load_der_x509_csr(changed).public_bytes(PEM).decode()
    with pytest.raises(worker_cert.CertificateProblem, match="signed by its own key"):
        worker_cert.load_csr(forged, uri(4712).value)


# ---------- cert-manager ----------


def test_t05_cert_manager_down_then_back(service: Service) -> None:
    service.record()
    service.k8s.mode = "wait"
    csr = make_csr(uri(RENTAL))
    for _ in range(3):
        code, _, headers = service.enroll(csr)
        assert (code, headers["Retry-After"]) == (202, "3")
    service.k8s.mode = "issue"
    assert service.enroll(csr)[0] == 200
    assert len(service.k8s.created) == 1


def test_denied_request_is_final(service: Service) -> None:
    service.record()
    service.k8s.mode = "deny"
    csr = make_csr(uri(RENTAL))
    service.enroll(csr)
    assert service.enroll(csr)[0] == 403
    service.k8s.mode = "issue"
    assert service.enroll(csr)[0] == 403
    assert service.enroll(make_csr(uri(RENTAL)))[0] == 409


def test_failed_request_is_sent_again_for_the_same_csr(service: Service) -> None:
    service.record()
    service.k8s.mode = "fail"
    csr = make_csr(uri(RENTAL))
    service.enroll(csr)
    assert service.enroll(csr)[0] == 503
    assert service.k8s.requests == []
    service.k8s.mode = "issue"
    service.enroll(csr)
    assert service.enroll(csr)[0] == 200


def test_refused_by_admission(service: Service, caplog: pytest.LogCaptureFixture) -> None:
    service.record()
    service.settings = dataclasses.replace(service.settings, enrollment_issuer="vast-mtls-ca")
    service.restart()
    assert service.enroll(make_csr(uri(RENTAL)))[0] == 503
    assert "Kubernetes answered 403" in caplog.text
    assert service.k8s.requests == []


def test_kubernetes_down(service: Service) -> None:
    service.record()
    service.k8s.down = True
    code, answer, headers = service.enroll(make_csr(uri(RENTAL)))
    assert (code, answer, headers["Retry-After"]) == (503, {"message": "try again later"}, "15")


def test_unexpected_error_shows_no_detail(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _broken(**_: Any) -> Any:
        raise RuntimeError(TOKEN)

    monkeypatch.setattr(service.k8s, "get_namespaced_custom_object", _broken)
    code, answer, _ = service.ask_identity()
    assert (code, answer) == (503, {"message": "try again later"})
    assert "RuntimeError" in caplog.text
    assert TOKEN not in caplog.text


def test_same_request_created_on_another_connection(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.record()

    def _exists(**_: Any) -> Any:
        raise ApiException(status=409)

    monkeypatch.setattr(service.k8s, "create_namespaced_custom_object", _exists)
    assert service.enroll(make_csr(uri(RENTAL)))[0] == 202


WRONG: dict[str, Any] = {
    "another key": lambda: {"public_key": new_key().public_key()},
    "another identity": lambda: {"names": [uri(RENTAL + 1)]},
    "extra name": lambda: {"names": [uri(RENTAL), x509.DNSName("a.example.com")]},
    "subject": lambda: {"subject": "admin"},
    "server auth": lambda: {"usages": (ExtendedKeyUsageOID.SERVER_AUTH,)},
    "both usages": lambda: {
        "usages": (ExtendedKeyUsageOID.CLIENT_AUTH, ExtendedKeyUsageOID.SERVER_AUTH)},
    "CA": lambda: {"ca": True},
    "30 days": lambda: {"hours": 720},
    "expired": lambda: {"start": now() - dt.timedelta(hours=25)},
    "not valid yet": lambda: {"start": now() + dt.timedelta(hours=1)},
    "another CA": lambda: {"by": Ca("other")},
    "another CA of the same name": lambda: {"by": Ca()},
}


@pytest.mark.parametrize("case", WRONG)
def test_wrong_certificate_never_leaves(service: Service, case: str) -> None:
    service.record()
    service.k8s.sign_with = WRONG[case]()
    csr = make_csr(uri(RENTAL))
    service.enroll(csr)
    code, answer, _ = service.enroll(csr)
    assert (code, answer["message"]) == (503, "the issued certificate is not usable")
    assert "certificate" not in _status(service)


def test_certificate_from_an_expired_ca() -> None:
    old = Ca(days=-1)
    csr = x509.load_pem_x509_csr(make_csr(uri(RENTAL)).encode())
    pem = old.sign(csr.public_key(), uri(RENTAL)).public_bytes(PEM)
    with pytest.raises(worker_cert.CertificateProblem, match="trusted worker CA"):
        worker_cert.check_issued(pem, csr, uri(RENTAL).value, [old.cert], now())


def test_unreadable_certificate() -> None:
    csr = x509.load_pem_x509_csr(make_csr(uri(RENTAL)).encode())
    with pytest.raises(worker_cert.CertificateProblem, match="cannot be read"):
        worker_cert.check_issued(b"", csr, uri(RENTAL).value, [], now())


# ---------- renewal ----------


def _renewed(service: Service, worker: Worker) -> Worker:
    key = new_key()
    csr = make_csr(uri(RENTAL), key=key)
    service.renew(worker, csr)
    code, answer, _ = service.renew(worker, csr)
    assert code == 200, answer
    return Worker(key, answer["certificate"], csr)


def test_renewal_chain(service: Service) -> None:
    service.record()
    first = service.worker()
    second = _renewed(service, first)
    third = _renewed(service, second)
    assert len({w.certificate for w in (first, second, third)}) == 3
    assert len(service.k8s.requests) == 1, "requests of earlier certificates are removed"
    assert service.enroll(first.csr)[0] == 403, "the token stays spent"
    code, answer, _ = service.renew(first, make_csr(uri(RENTAL)))
    assert (code, answer["message"]) == (401, "not the latest certificate of this launch")


def test_renewal_works_after_the_token_expired(service: Service) -> None:
    record = service.record()
    worker = service.worker()
    record["spec"]["expiresAt"] = PAST
    _renewed(service, worker)


def test_lost_answer_to_a_renewal(service: Service) -> None:
    service.record()
    first = service.worker()
    second = _renewed(service, first)
    code, answer, _ = service.renew(first, second.csr)
    assert (code, answer["certificate"]) == (200, second.certificate)
    assert service.renew(first, make_csr(uri(RENTAL)))[0] == 409


def test_renewal_needs_a_new_key_and_the_same_identity(service: Service) -> None:
    service.record()
    worker = service.worker()
    assert service.renew(worker, make_csr(uri(RENTAL), key=worker.key))[0] == 422
    assert service.renew(worker, make_csr(uri(RENTAL + 1)))[0] == 422
    assert len(service.k8s.created) == 1


def test_renewal_without_a_client_certificate(service: Service) -> None:
    service.record()
    service.worker()
    assert service.renew(None, make_csr(uri(RENTAL)))[0] == 401


def test_certificate_of_another_launch(service: Service) -> None:
    service.record()
    worker = service.worker()
    service.record("f" * 12, rentalId=RENTAL + 1)
    assert service.renew(worker, make_csr(uri(RENTAL + 1)), "f" * 12)[0] == 401
    assert service.renew(worker, make_csr(uri(RENTAL)), "e" * 12)[0] == 401


@pytest.mark.parametrize("case", ["expired", "foreign CA", "server certificate"])
def test_bad_client_certificate_fails_the_handshake(service: Service, case: str) -> None:
    service.record()
    service.worker()
    key = new_key()
    ca = Ca() if case == "foreign CA" else service.ca
    options: dict[str, Any] = {
        "expired": {"start": now() - dt.timedelta(hours=25)}, "foreign CA": {},
        "server certificate": {"usages": (ExtendedKeyUsageOID.SERVER_AUTH,)},
    }[case]
    cert = ca.sign(key.public_key(), uri(RENTAL), **options).public_bytes(PEM).decode()
    with pytest.raises(HANDSHAKE_FAILED):
        service.renew(Worker(key, cert, ""), make_csr(uri(RENTAL)))


def test_t06_ca_rotation(service: Service, caplog: pytest.LogCaptureFixture) -> None:
    """Both roots in the bundle, then the new issuer, then only the new root."""
    caplog.set_level(logging.INFO)
    service.record()
    first = service.worker()
    new = Ca("gpu-worker-ca-2027")
    bundle = service.folder / "ca.crt"
    bundle.write_bytes(service.ca.pem + new.pem)
    service.k8s.ca = new
    second = _renewed(service, first)
    bundle.write_bytes(new.pem)
    _renewed(service, second)
    assert "Loaded changed TLS files" in caplog.text
    with pytest.raises(HANDSHAKE_FAILED):
        service.renew(first, second.csr)


def test_unreadable_tls_file_keeps_the_service_up(
    service: Service, caplog: pytest.LogCaptureFixture
) -> None:
    service.record()
    (service.folder / "tls.crt").write_text("half")
    service.worker()
    assert "Keeping the earlier TLS files" in caplog.text


# ---------- revocation ----------


def test_revoked_identity_gets_nothing(service: Service) -> None:
    record = service.record()
    worker = service.worker()
    record["spec"]["revokedAt"] = now().isoformat()
    for code, answer, _ in (
        service.enroll(worker.csr),
        service.renew(worker, make_csr(uri(RENTAL))),
        service.ask_identity(),
    ):
        assert (code, answer["message"]) == (403, "the identity is revoked")


def test_record_being_deleted_counts_as_revoked(service: Service) -> None:
    service.record()["metadata"]["deletionTimestamp"] = now().isoformat()
    assert service.enroll(make_csr(uri(RENTAL)))[0] == 403


def test_deleted_record_ends_renewal(service: Service) -> None:
    service.record()
    worker = service.worker()
    del service.k8s.objects[(ENROLLMENTS, LAUNCH)]
    assert service.renew(worker, make_csr(uri(RENTAL)))[0] == 401


@pytest.mark.parametrize("field", ["request", "certificate"])
def test_revocation_wins_a_race(
    service: Service, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """The operator revokes between the service's read and its write."""
    record = service.record()
    real = service.k8s.patch_namespaced_custom_object_status

    def _patch(**kw: Any) -> Any:
        if field in kw["body"]["status"] and "revokedAt" not in record["spec"]:
            record["spec"]["revokedAt"] = now().isoformat()
            record["metadata"]["resourceVersion"] += "0"
        return real(**kw)

    monkeypatch.setattr(service.k8s, "patch_namespaced_custom_object_status", _patch)
    csr = make_csr(uri(RENTAL))
    answers = [service.enroll(csr) for _ in range(3)]
    assert answers[-1][0] == 403
    assert not any("certificate" in answer for _, answer, _ in answers)


@pytest.mark.parametrize("status", [409, 403])
def test_record_that_cannot_be_written(
    service: Service, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    service.record()

    def _refuse(**_: Any) -> Any:
        raise ApiException(status=status)

    monkeypatch.setattr(service.k8s, "patch_namespaced_custom_object_status", _refuse)
    assert service.enroll(make_csr(uri(RENTAL)))[0] == 503
    assert service.k8s.created == []


# ---------- cleaning up requests ----------


def test_failed_cleanup_does_not_keep_the_certificate(
    service: Service, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service.record()

    def _broken(**_: Any) -> Any:
        raise ApiException(status=500)

    monkeypatch.setattr(service.k8s, "list_namespaced_custom_object", _broken)
    service.worker()
    assert "old requests stay" in caplog.text


def test_delete_of_a_missing_request_is_fine(service: Service) -> None:
    rules = service.server.service
    rules._delete_request("missing")
    service.k8s.down = True
    with pytest.raises(ApiException):
        rules._delete_request("missing")


# ---------- connections ----------


def test_silent_connection_does_not_block_others(service: Service) -> None:
    service.record()
    with socket.create_connection(service.server.server_address[:2]):
        service.worker()


def test_slow_connection_is_cut_off(service: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(enrollment_service, "REQUEST_SECONDS", 0.1)
    with socket.create_connection(service.server.server_address[:2], timeout=5) as silent:
        assert silent.recv(1) == b""


def test_number_of_connections_is_limited(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service.server, "_free", threading.BoundedSemaphore(1))
    address = service.server.server_address[:2]
    with socket.create_connection(address, timeout=5):
        time.sleep(0.1)
        with socket.create_connection(address, timeout=5) as second:
            assert second.recv(1) == b""


def test_abort_of_a_closed_connection() -> None:
    closed = socket.socket()
    closed.close()
    enrollment_service._abort(closed)


# ---------- the process ----------


def test_main_serves_with_the_cluster_configuration(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    served: list[Any] = []
    monkeypatch.setattr(enrollment_service, "CONFIG", service.settings)
    monkeypatch.setattr(
        enrollment_service.config, "load_incluster_config", lambda: served.append("config"))
    monkeypatch.setattr(Server, "serve_forever", lambda self: served.append(self))
    enrollment_service.main(service.files, 0)
    assert served[0] == "config"
    served[1].server_close()


def test_main_needs_a_trust_domain() -> None:
    with pytest.raises(SystemExit, match="TRUST_DOMAIN"):
        enrollment_service.main()


def test_unreadable_certificate_request_is_not_a_missing_one(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.record()
    read = service.k8s.get_namespaced_custom_object

    def _requests_down(**kw: Any) -> Any:
        if kw["plural"] == REQUESTS:
            raise ApiException(status=500)
        return read(**kw)

    monkeypatch.setattr(service.k8s, "get_namespaced_custom_object", _requests_down)
    code, answer, _ = service.enroll(make_csr(uri(RENTAL)))
    assert (code, answer) == (503, {"message": "try again later"})
    assert not service.k8s.created

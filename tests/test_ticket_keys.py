"""POST /v1/ticket-keys: who may ask, what is served, changes at run time."""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests.pki import DOMAIN, ENROLLMENTS, make_csr, now, uri
from tests.test_chart_rbac import ENROLLMENT, SCOPED, _chart
from tests.test_enrollment_service import (
    HANDSHAKE_FAILED,
    LAUNCH,
    RENTAL,
    Reply,
    Service,
    Worker,
    _renewed,
)
from vastai_operator import enrollment_service, ticket_keys
from vastai_operator.config import CONFIG, OperatorConfig
from vastai_operator.enrollment_service import Enrollment, Files, Server

ISSUER = "https://gateway.example.com"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def jwk(kid: str = "a", private: bool = False, **fields: Any) -> dict[str, Any]:
    key = Ed25519PrivateKey.generate()
    found = {"kty": "OKP", "crv": "Ed25519", "kid": kid,
             "x": _b64(key.public_key().public_bytes_raw())}
    if private:
        found["d"] = _b64(key.private_bytes_raw())
    return {name: value for name, value in (found | fields).items() if value is not None}


class KeyService(Service):
    issuer = ISSUER

    @property
    def jwks(self) -> Path:
        return self.folder / "jwks.json"

    def start(self) -> Server:
        self.settings = dataclasses.replace(
            CONFIG, enrollment_trust_domain=DOMAIN, ticket_issuer=self.issuer)
        server = super().start()
        server.service = Enrollment(
            self.k8s, self.files.worker_ca, self.settings, ticket_keys=self.jwks)
        return server

    def publish(self, *keys: Any) -> None:
        self.jwks.write_text(json.dumps({"keys": keys}))

    def ask(self, worker: Worker | None, launch_id: str = LAUNCH) -> Reply:
        return self.post("/v1/ticket-keys", {"launchId": launch_id}, worker)

    def kids(self, worker: Worker) -> list[str]:
        code, answer, _ = self.ask(worker)
        assert (code, answer.get("issuer")) == (200, ISSUER), answer
        return [key["kid"] for key in json.loads(answer["jwks"])["keys"]]


@pytest.fixture
def service(tmp_path: Path) -> Iterator[KeyService]:
    running = KeyService(tmp_path)
    running.publish(jwk())
    yield running
    running.stop()


@pytest.fixture
def worker(service: KeyService) -> Worker:
    service.record()
    return service.worker()


# ---------- what is served ----------


def test_the_set_and_the_issuer(service: KeyService, worker: Worker) -> None:
    keys = [jwk("old"), jwk("new", alg="EdDSA", use="sig")]
    service.publish(*keys)
    code, answer, headers = service.ask(worker)
    assert code == 200
    assert answer.keys() == {"issuer", "jwks"}
    assert (answer["issuer"], json.loads(answer["jwks"])) == (ISSUER, {"keys": keys})
    assert headers["Cache-Control"] == "no-store"


def test_a_rotation_needs_no_restart(service: KeyService, worker: Worker) -> None:
    old, new = jwk("old"), jwk("new")
    for keys in ([old], [old, new], [new]):
        service.publish(*keys)
        assert service.kids(worker) == [key["kid"] for key in keys]


def test_asking_changes_nothing(service: KeyService, worker: Worker) -> None:
    before = json.dumps(service.k8s.objects[(ENROLLMENTS, LAUNCH)])
    service.kids(worker)
    assert json.dumps(service.k8s.objects[(ENROLLMENTS, LAUNCH)]) == before


PRIVATE = jwk(private=True)
BAD: dict[str, Any] = {
    "private": {"keys": [PRIVATE]},
    "private next to a public one": {"keys": [jwk("b"), PRIVATE]},
    "empty private part": {"keys": [jwk(d="")]},
    "no keys": {"keys": []},
    "nothing": {},
    "not a set": [jwk()],
    "keys is an object": {"keys": jwk()},
    "more than keys": {"keys": [jwk()], "d": "x"},
    "not an object": {"keys": ["a"]},
    "repeated kid": {"keys": [jwk(), jwk()]},
    "too many": {"keys": [jwk(str(n)) for n in range(ticket_keys.MAX_KEYS + 1)]},
    "no kid": {"keys": [jwk(kid=None)]},  # type: ignore[arg-type]
    "empty kid": {"keys": [jwk("")]},
    "kid is a number": {"keys": [jwk(kid=1)]},  # type: ignore[arg-type]
    "no type": {"keys": [jwk(kty=None)]},
    "RSA": {"keys": [{"kty": "RSA", "kid": "a", "n": "AQAB", "e": "AQAB"}]},
    "symmetric": {"keys": [{"kty": "oct", "kid": "a", "k": "c2VjcmV0"}]},
    "another curve": {"keys": [jwk(crv="X25519")]},
    "another algorithm": {"keys": [jwk(alg="HS256")]},
    "for encryption": {"keys": [jwk(use="enc")]},
    "unknown field": {"keys": [jwk(x5u="https://evil.example")]},
    "short x": {"keys": [jwk(x="AAAA")]},
    "x is not base64url": {"keys": [jwk(x="+" * 43)]},
    "x is a list": {"keys": [jwk(x=[])]},
}


def _refused(
    service: KeyService, worker: Worker, caplog: pytest.LogCaptureFixture
) -> None:
    code, answer, headers = service.ask(worker)
    assert (code, answer) == (503, {"message": "the ticket keys are not usable"})
    assert headers["Retry-After"] == "15"
    assert "The ticket keys are not served" in caplog.text


@pytest.mark.parametrize("case", BAD)
def test_a_bad_set_is_not_served(
    service: KeyService, worker: Worker, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    text = json.dumps(BAD[case])
    service.jwks.write_text(text)
    _refused(service, worker, caplog)
    assert PRIVATE["d"] not in caplog.text
    # Somebody must learn that this key has leaked.
    assert ("is private, replace it" in caplog.text) == ("private" in case)
    service.publish(jwk("repaired"))
    assert service.kids(worker) == ["repaired"]


@pytest.mark.parametrize("raw", [b"", b"{", b"\xff", b"[" * 100_000, None])
def test_an_unreadable_file(
    service: KeyService, worker: Worker, caplog: pytest.LogCaptureFixture, raw: bytes | None
) -> None:
    """None is a ConfigMap that does not exist. Certificates go on."""
    if raw is None:
        service.jwks.unlink()
    else:
        service.jwks.write_bytes(raw)
    _refused(service, worker, caplog)
    _renewed(service, worker)


def test_a_private_key_hidden_by_a_repeated_field(service: KeyService, worker: Worker) -> None:
    """JSON readers take the last one. What was checked is served, not the file."""
    service.jwks.write_text(
        f'{{"keys": [{json.dumps(PRIVATE)}], "keys": [{json.dumps(jwk("b"))}]}}')
    _, answer, _ = service.ask(worker)
    assert PRIVATE["d"] not in answer["jwks"]


# ---------- who may ask ----------


def test_without_a_certificate(service: KeyService, worker: Worker) -> None:
    code, answer, _ = service.ask(None)
    assert (code, answer.keys()) == (401, {"message"})


def test_only_the_latest_certificate_of_the_same_launch(
    service: KeyService, worker: Worker
) -> None:
    service.record("f" * 12, rentalId=RENTAL + 1)
    assert service.ask(worker, "f" * 12)[0] == 401
    assert service.ask(worker, "e" * 12)[0] == 401
    second = _renewed(service, worker)
    assert service.kids(worker) == ["a"], "its renewal may still be under way"
    third = _renewed(service, second)
    assert service.ask(worker)[0] == 401
    assert service.kids(third) == ["a"]


@pytest.mark.parametrize("how", ["revoked", "being deleted", "deleted"])
def test_an_inactive_rental(service: KeyService, worker: Worker, how: str) -> None:
    record = service.k8s.objects[(ENROLLMENTS, LAUNCH)]
    if how == "revoked":
        record["spec"]["revokedAt"] = now().isoformat()
    elif how == "being deleted":
        record["metadata"]["deletionTimestamp"] = now().isoformat()
    else:
        del service.k8s.objects[(ENROLLMENTS, LAUNCH)]
    code, answer, _ = service.ask(worker)
    assert (code, "jwks" in answer) == (401 if how == "deleted" else 403, False)


def test_an_expired_certificate(service: KeyService, worker: Worker) -> None:
    old = service.ca.sign(
        worker.key.public_key(), uri(RENTAL), start=now() - dt.timedelta(hours=25))
    pem = old.public_bytes(serialization.Encoding.PEM).decode()
    with pytest.raises(HANDSHAKE_FAILED):
        service.ask(Worker(worker.key, pem, ""))


@pytest.mark.parametrize("body", [{}, {"launchId": 1}])
def test_a_malformed_body(service: KeyService, worker: Worker, body: Any) -> None:
    assert service.post("/v1/ticket-keys", body, worker)[0] == 400


def test_kubernetes_down(service: KeyService, worker: Worker) -> None:
    service.k8s.down = True
    assert service.ask(worker)[0] == 503


# ---------- off, and how it is turned on ----------


def test_off_is_an_unknown_path(service: KeyService, worker: Worker) -> None:
    service.issuer = ""
    service.restart()
    for who in (worker, None):
        assert service.ask(who)[:2] == service.post("/v1/other", {}, who)[:2]
    assert service.renew(worker, make_csr(uri(RENTAL)))[0] == 202


def test_the_process_gets_its_settings(
    service: KeyService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VAST_TICKET_ISSUER", ISSUER)
    assert OperatorConfig.from_env().ticket_issuer == ISSUER
    served: list[Server] = []
    monkeypatch.setattr(enrollment_service, "CONFIG", service.settings)
    monkeypatch.setattr(enrollment_service.config, "load_incluster_config", lambda: None)
    monkeypatch.setattr(Server, "serve_forever", lambda self: served.append(self))
    enrollment_service.main(dataclasses.replace(service.files, ticket_keys=service.jwks), 0)
    served[0].server_close()
    assert served[0].service._ticket_keys == service.jwks


KEYS = ("--set", "enrollment.ticketKeys.configMapName=gateway-keys")


def _pod(*args: str) -> dict[str, Any]:
    docs = yaml.safe_load_all(_chart(*ENROLLMENT, *SCOPED, *args).stdout)
    (pod,) = [d["spec"]["template"]["spec"] for d in docs
              if d and d["kind"] == "Deployment" and d["metadata"]["namespace"] != "sys"]
    return dict(pod)


def test_chart_mounts_the_config_map() -> None:
    pod = _pod(*KEYS, "--set", f"enrollment.ticketKeys.issuer={ISSUER}",
               "--set", "enrollment.ticketKeys.key=keys.json")
    (container,) = pod["containers"]
    assert {"name": "VAST_TICKET_ISSUER", "value": ISSUER} in container["env"]
    (mount,) = [m for m in container["volumeMounts"] if m["name"] == "ticket-keys"]
    # A subPath mount would never see a change.
    assert mount == {"name": "ticket-keys", "readOnly": True,
                     "mountPath": str(Files.ticket_keys.parent)}
    (volume,) = [v for v in pod["volumes"] if v["name"] == "ticket-keys"]
    assert volume["configMap"] == {
        "name": "gateway-keys", "optional": True,
        "items": [{"key": "keys.json", "path": Files.ticket_keys.name}]}


def test_chart_without_ticket_keys() -> None:
    pod = str(_pod())
    assert "ticket-keys" not in pod
    assert "VAST_TICKET_ISSUER" not in pod


def test_chart_needs_the_issuer() -> None:
    result = _chart(*ENROLLMENT, *SCOPED, *KEYS)
    assert result.returncode != 0
    assert "enrollment.ticketKeys.issuer is required" in result.stderr

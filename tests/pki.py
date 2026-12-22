"""The Kubernetes side of worker certificates: records, cert-manager, a CA.

``PkiK8s`` accepts a CertificateRequest only when the admission and approval
policies of the ``gpu-worker`` issuer would (not part of
this repository), and keeps the immutable fields of a
VastEnrollment. Keys are made for the test run.
"""

from __future__ import annotations

import base64
import datetime as dt
import ipaddress
import re
import threading
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import AttributeOID, ExtendedKeyUsageOID, NameOID
from kubernetes.client import ApiException

from tests.fake_k8s import FakeK8s

DOMAIN = "gpu.example.com"
ENROLLMENTS, REQUESTS = "vastenrollments", "certificaterequests"
PEM = serialization.Encoding.PEM
Key = ec.EllipticCurvePrivateKey


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def new_key() -> Key:
    return ec.generate_private_key(ec.SECP256R1())


def uri(rental: int, generation: int = 1) -> x509.UniformResourceIdentifier:
    return x509.UniformResourceIdentifier(f"spiffe://{DOMAIN}/worker/{rental}/{generation}")


def _subject(name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)] if name else [])


def make_csr(
    *names: x509.GeneralName, key: Any = None, subject: str = "", extensions: Any = (),
    digest: Any = None, password: bytes = b"",
) -> str:
    builder = x509.CertificateSigningRequestBuilder().subject_name(_subject(subject))
    if names:
        builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=True)
    for extension in extensions:
        builder = builder.add_extension(extension, critical=False)
    if password:
        builder = builder.add_attribute(AttributeOID.CHALLENGE_PASSWORD, password)
    return builder.sign(key or new_key(), digest or hashes.SHA256()).public_bytes(PEM).decode()


class Ca:
    def __init__(self, name: str = "gpu-worker-ca", days: int = 365) -> None:
        self.key = new_key()
        self.cert = (
            x509.CertificateBuilder().subject_name(_subject(name)).issuer_name(_subject(name))
            .public_key(self.key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now() - dt.timedelta(days=400))
            .not_valid_after(now() + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True,
                content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, encipher_only=False, decipher_only=False,
            ), critical=True)
            .sign(self.key, hashes.SHA256())
        )

    @property
    def pem(self) -> bytes:
        return self.cert.public_bytes(PEM)

    def sign(
        self, public_key: Any, *names: x509.GeneralName, start: dt.datetime | None = None,
        hours: float = 24, usages: Any = (ExtendedKeyUsageOID.CLIENT_AUTH,), ca: bool = False,
        subject: str = "",
    ) -> x509.Certificate:
        start = start or now()
        authority = x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key())
        return (
            x509.CertificateBuilder().subject_name(_subject(subject))
            .issuer_name(self.cert.subject)
            .public_key(public_key).serial_number(x509.random_serial_number())
            .not_valid_before(start).not_valid_after(start + dt.timedelta(hours=hours))
            .add_extension(x509.SubjectAlternativeName(names), critical=True)
            .add_extension(x509.ExtendedKeyUsage(usages), critical=False)
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .add_extension(authority, critical=False)
            .sign(self.key, hashes.SHA256())
        )


def write_key(path: Path, key: Key) -> None:
    path.write_bytes(key.private_bytes(
        PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))


def write_server_certificate(folder: Path, ca: Ca) -> None:
    key = new_key()
    cert = ca.sign(
        key.public_key(), x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        usages=(ExtendedKeyUsageOID.SERVER_AUTH,),
    )
    write_key(folder / "tls.key", key)
    (folder / "tls.crt").write_bytes(cert.public_bytes(PEM))


class PkiK8s(FakeK8s):
    """FakeK8s that several threads may use, with cert-manager behind it."""

    def __init__(self, ca: Ca) -> None:
        super().__init__()
        self.ca = ca
        self.lock = threading.RLock()
        # "issue", "wait" (cert-manager is down), "deny" or "fail".
        self.mode = "issue"
        self.sign_with: dict[str, Any] = {}
        self.created: list[dict[str, Any]] = []
        self.down = False

    def _of(self, wanted: str) -> list[dict[str, Any]]:
        return [obj for (plural, _), obj in self.objects.items() if plural == wanted]

    @property
    def records(self) -> list[dict[str, Any]]:
        return self._of(ENROLLMENTS)

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self._of(REQUESTS)

    def _enter(self, plural: str) -> None:
        if self.down and plural in (ENROLLMENTS, REQUESTS):
            raise ApiException(status=500)

    def get_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        with self.lock:
            self._enter(kw["plural"])
            request = self.objects.get((REQUESTS, kw["name"]))
            if kw["plural"] == REQUESTS and request:
                self._decide(request)
            return super().get_namespaced_custom_object(**kw)

    def patch_namespaced_custom_object_status(self, **kw: Any) -> dict[str, Any]:
        with self.lock:
            self._enter(kw["plural"])
            return super().patch_namespaced_custom_object_status(**kw)

    def list_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        with self.lock:
            self._enter(kw["plural"])
            return super().list_namespaced_custom_object(**kw)

    def patch_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        with self.lock:
            self._enter(kw["plural"])
            if kw["plural"] == ENROLLMENTS:
                old = self.objects.get((ENROLLMENTS, kw["name"]), {}).get("spec", {})
                if any(old.get(name, new) != new for name, new in kw["body"]["spec"].items()):
                    raise ApiException(status=422)
            return super().patch_namespaced_custom_object(**kw)

    def create_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        with self.lock:
            self._enter(kw["plural"])
            if kw["plural"] == REQUESTS:
                self._admit(kw["body"])
                self.created.append(kw["body"])
            return super().create_namespaced_custom_object(**kw)

    def delete_namespaced_custom_object(self, **kw: Any) -> None:
        with self.lock:
            self._enter(kw["plural"])
            gone = self.objects.get((kw["plural"], kw["name"]))
            super().delete_namespaced_custom_object(**kw)
            uid = gone["metadata"]["uid"] if gone else None
            for key, obj in list(self.objects.items()):
                owners = obj["metadata"].get("ownerReferences") or []
                if uid in [owner["uid"] for owner in owners]:
                    del self.objects[key]

    # ---------- cert-manager ----------

    @staticmethod
    def _admit(body: dict[str, Any]) -> None:
        spec = body["spec"]
        issuer = {"group": "cert-manager.io", "kind": "Issuer", "name": "gpu-worker"}
        usages = ["client auth", "digital signature"]
        if spec["issuerRef"] != issuer or sorted(spec["usages"]) != usages or spec.get("isCA"):
            raise ApiException(status=403)

    @staticmethod
    def _approved(request: dict[str, Any], csr: x509.CertificateSigningRequest) -> bool:
        (extension,) = csr.extensions
        (name,) = extension.value
        found = re.fullmatch(
            rf"spiffe://{re.escape(DOMAIN)}/worker/([1-9][0-9]{{0,18}})/([1-9][0-9]{{0,9}})",
            name.value,
        )
        return bool(
            found and not csr.subject.rdns and request["spec"]["duration"] == "24h"
            and request["metadata"]["name"].startswith(f"gpu-{found[1]}-{found[2]}-")
        )

    def _decide(self, request: dict[str, Any]) -> None:
        if request["status"] or self.mode == "wait":
            return
        csr = x509.load_pem_x509_csr(base64.b64decode(request["spec"]["request"]))
        if self.mode == "deny" or not self._approved(request, csr):
            request["status"] = {"conditions": [
                {"type": "Denied", "status": "True"},
                {"type": "Ready", "status": "False", "reason": "Denied"},
            ]}
            return
        approved = {"type": "Approved", "status": "True"}
        if self.mode == "fail":
            request["status"] = {"conditions": [
                approved, {"type": "Ready", "status": "False", "reason": "Failed"},
            ]}
            return
        options = {
            "names": list(next(iter(csr.extensions)).value), "public_key": csr.public_key(),
            "by": self.ca,
        } | self.sign_with
        names, public_key, ca = (options.pop(name) for name in ("names", "public_key", "by"))
        cert = ca.sign(public_key, *names, **options)
        request["status"] = {
            "conditions": [approved, {"type": "Ready", "status": "True", "reason": "Issued"}],
            "certificate": base64.b64encode(cert.public_bytes(PEM)).decode(),
        }

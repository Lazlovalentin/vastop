"""What a worker's certificate request may contain, and what may come back.

The same rules as the approval policy of the ``gpu-worker`` issuer, checked
before the one-time token is spent and again on the issued certificate.
Error texts never repeat anything from the request.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

LIFETIME = dt.timedelta(hours=24)
CLOCK_SKEW = dt.timedelta(minutes=5)

_PARSE_ERRORS = (
    ValueError, TypeError, UnsupportedAlgorithm, x509.DuplicateExtension,
    x509.UnsupportedGeneralNameType,
)


class CertificateProblem(ValueError):
    """The request or the certificate is not what this identity may have."""


def load_csr(pem: str, identity: str) -> x509.CertificateSigningRequest:
    """A P-256 request for exactly ``identity`` and nothing else."""
    try:
        csr = x509.load_pem_x509_csr(pem.encode())
        problem = _csr_problem(csr, identity)
    except _PARSE_ERRORS as exc:
        raise CertificateProblem("the CSR cannot be read") from exc
    if problem:
        raise CertificateProblem(problem)
    return csr


def _csr_problem(csr: x509.CertificateSigningRequest, identity: str) -> str | None:
    key = csr.public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        return "the key must be ECDSA P-256"
    if not isinstance(csr.signature_hash_algorithm, hashes.SHA256) or not csr.is_signature_valid:
        return "the CSR must be signed by its own key with SHA-256"
    if csr.subject.rdns:
        return "the subject must be empty"
    if len(list(csr.attributes)) != 1 or len(csr.extensions) != 1 or not _names_only(
        csr.extensions, identity
    ):
        return "the CSR must contain one URI SAN with the identity and no other extension"
    return None


def _names_only(extensions: x509.Extensions, identity: str) -> bool:
    names = [e.value for e in extensions if isinstance(e.value, x509.SubjectAlternativeName)]
    return len(names) == 1 and list(names[0]) == [x509.UniformResourceIdentifier(identity)]


def check_issued(
    pem: bytes, csr: x509.CertificateSigningRequest, identity: str,
    roots: Iterable[x509.Certificate], now: dt.datetime,
) -> x509.Certificate:
    """The certificate for ``csr``, signed directly by one of the worker CAs."""
    try:
        cert = x509.load_pem_x509_certificates(pem)[0]
        problem = _issued_problem(cert, csr, identity, roots, now)
    except (*_PARSE_ERRORS, x509.ExtensionNotFound) as exc:
        raise CertificateProblem("the certificate cannot be read") from exc
    if problem:
        raise CertificateProblem(problem)
    return cert


def _issued_problem(
    cert: x509.Certificate, csr: x509.CertificateSigningRequest, identity: str,
    roots: Iterable[x509.Certificate], now: dt.datetime,
) -> str | None:
    if cert.public_key() != csr.public_key():
        return "the certificate is for another key"
    if cert.subject.rdns or not _names_only(cert.extensions, identity):
        return "the certificate names another identity"
    usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    if list(usage) != [ExtendedKeyUsageOID.CLIENT_AUTH]:
        return "the certificate is not for client authentication only"
    if cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
        return "the certificate is a CA"
    start, end = cert.not_valid_before_utc, cert.not_valid_after_utc
    if not start - CLOCK_SKEW <= now < end or end - start > LIFETIME + CLOCK_SKEW:
        return "the certificate has a wrong validity"
    if not any(_signed_by(cert, root) for root in roots if now < root.not_valid_after_utc):
        return "the certificate is not from a trusted worker CA"
    return None


def _signed_by(cert: x509.Certificate, root: x509.Certificate) -> bool:
    try:
        cert.verify_directly_issued_by(root)
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True

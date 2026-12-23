"""The public keys with which a rental checks the tickets of the Gateway.

A JWK Set in a mounted file, read on every call: whoever changes the ConfigMap
needs no rollout. One bad key refuses the whole set, because a skipped key would
show up only later, as refused tickets. Errors never quote the file: somebody may
have put a private key into it.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# A rotation needs two. The agent reads an answer of at most 64 KiB.
MAX_KEYS = 16
_REQUIRED = {"kty", "crv", "kid", "x"}
_FIXED = {"kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "use": "sig"}
_KID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_X_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # 32 bytes


class KeySetProblem(Exception):
    """The set must not be served. The text is safe for logs."""


def read(path: Path) -> str:
    """The set as JSON, written again from what was checked."""
    try:
        document = json.loads(path.read_bytes())
    except OSError as exc:
        raise KeySetProblem(f"the file cannot be read: {type(exc).__name__}") from None
    except (ValueError, RecursionError):
        raise KeySetProblem("the file is not JSON") from None
    if not isinstance(document, dict) or document.keys() != {"keys"}:
        raise KeySetProblem("the file is not a JWK Set with only 'keys'")
    keys = document["keys"]
    if not isinstance(keys, list) or not 1 <= len(keys) <= MAX_KEYS:
        raise KeySetProblem(f"the set needs 1 to {MAX_KEYS} keys")
    for number, key in enumerate(keys, 1):
        _check(number, key)
    if len({key["kid"] for key in keys}) != len(keys):
        raise KeySetProblem("a kid is repeated")
    return json.dumps({"keys": keys})


def _check(number: int, key: Any) -> None:
    if not isinstance(key, dict):
        raise KeySetProblem(f"key {number} is not an object")
    if "d" in key:
        raise KeySetProblem(f"key {number} is private, replace it: it has leaked")
    if not _REQUIRED <= key.keys() <= _REQUIRED | _FIXED.keys():
        raise KeySetProblem(f"key {number} has missing or unknown fields")
    if any(key[name] != value for name, value in _FIXED.items() if name in key):
        raise KeySetProblem(f"key {number} is not an Ed25519 signature key")
    kid, x = key["kid"], key["x"]
    if not (isinstance(kid, str) and _KID_RE.fullmatch(kid)):
        raise KeySetProblem(f"key {number} has a wrong kid")
    if not (isinstance(x, str) and _X_RE.fullmatch(x)):
        raise KeySetProblem(f"key {number} has a wrong x")
    Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(x + "="))

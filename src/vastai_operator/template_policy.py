"""What a VastTemplate may contain, and whether Vast.ai stored what we sent.

Kopf-free, so the template and instance controllers and the tests share it.

Two jobs:

* ``normalize_*`` reduce the create payload and the template Vast.ai returns
  on readback to one comparable shape. ``spec_hash`` of that shape is written
  to status, and a readback that differs is drift.
* ``TemplatePolicy`` lists findings: mutable image tags, env keys or values
  that look like credentials, undeclared env or ports, launch-time overrides
  outside the allowlist, account-level env vars every instance inherits.
  Findings name keys, never values. Without ``spec.policy.enforce`` they are
  reported in status only, so templates that predate the policy keep working.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# Key names that hold credentials. Matched on the upper-cased key.
_SECRET_KEY_RE = re.compile(
    r"(PASSWORD|PASSWD|SECRET|TOKEN|PRIVATE_?KEY|API_?KEY|ACCESS_?KEY|CREDENTIAL|HMAC|"
    r"CLIENT_?KEY|AUTH)"
)
# Values that carry credentials whatever the key is called.
_SECRET_VALUE_RES = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]*:[^/\s@]+@", re.IGNORECASE),  # user:pass@ URL
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),  # GitHub token
    re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"),  # Hugging Face token
    re.compile(r"\bdop_v1_[a-f0-9]{40,}\b"),  # DigitalOcean token
)
_DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class TemplatePolicy:
    """``VastTemplate.spec.policy``.

    ``allowed_env`` / ``allowed_ports``: None = any. ``dynamic_env``: keys a
    VastInstance may set through ``envOverrides`` at launch (bootstrap data,
    launch id); everything else must come from the template. With
    ``allowed_account_env`` set, any other account-level env var is a finding,
    because Vast.ai injects every account env var into every instance.
    """

    enforce: bool = False
    allow_mutable_tag: bool = False
    allow_secret_env: bool = False
    allowed_env: frozenset[str] | None = None
    allowed_ports: frozenset[int] | None = None
    dynamic_env: frozenset[str] | None = None
    allowed_account_env: frozenset[str] | None = None

    @classmethod
    def from_spec(cls, spec: Mapping[str, Any]) -> TemplatePolicy:
        raw = spec.get("policy") or {}

        def keys(name: str) -> frozenset[str] | None:
            value = raw.get(name)
            return None if value is None else frozenset(str(v) for v in value)

        ports = raw.get("allowedPorts")
        return cls(
            enforce=bool(raw.get("enforce", False)),
            allow_mutable_tag=bool(raw.get("allowMutableTag", False)),
            allow_secret_env=bool(raw.get("allowSecretEnv", False)),
            allowed_env=keys("allowedEnv"),
            allowed_ports=None if ports is None else frozenset(int(p) for p in ports),
            dynamic_env=keys("dynamicEnv"),
            allowed_account_env=keys("allowedAccountEnv"),
        )



def image_findings(image: str | None, policy: TemplatePolicy) -> list[str]:
    if not image:
        return ["image is empty"]
    if policy.allow_mutable_tag or _DIGEST_RE.search(image):
        return []
    last = image.rsplit("/", 1)[-1]
    if ":" not in last:
        return [f"image {image} has no tag (resolves to latest)"]
    if last.rsplit(":", 1)[1] == "latest":
        return [f"image {image} uses the mutable tag latest"]
    return []


def secret_env_keys(env: Mapping[str, Any]) -> list[str]:
    """Env keys whose name or value looks like a credential. Values never leave."""
    hits = []
    for key, value in env.items():
        text = "" if value is None else str(value)
        if _SECRET_KEY_RE.search(key.upper()) or any(r.search(text) for r in _SECRET_VALUE_RES):
            hits.append(key)
    return sorted(hits)


def spec_findings(spec: Mapping[str, Any], policy: TemplatePolicy) -> list[str]:
    """Problems with a VastTemplate spec, worded without any secret value."""
    found = image_findings(spec.get("image"), policy)
    env = dict(spec.get("env") or {})
    if not policy.allow_secret_env:
        found += [f"env {k} looks like a credential" for k in secret_env_keys(env)]
    if policy.allowed_env is not None:
        found += [
            f"env {k} is not in policy.allowedEnv" for k in sorted(set(env) - policy.allowed_env)
        ]
    found += [
        f"env {k} value contains whitespace; Vast.ai splits the docker options on it"
        for k, v in sorted(env.items())
        if v is not None and re.search(r"\s", str(v))
    ]
    ports = {int(p) for p in spec.get("ports") or []}
    if policy.allowed_ports is not None:
        found += [
            f"port {p} is not in policy.allowedPorts" for p in sorted(ports - policy.allowed_ports)
        ]
    if spec.get("imageLogin") and not policy.allow_secret_env:
        found.append("imageLogin holds an inline registry credential; use imageLoginSecretRef")
    return found


def override_findings(overrides: Mapping[str, Any], policy: TemplatePolicy) -> list[str]:
    """Launch-time ``envOverrides`` a template's policy does not allow."""
    if policy.dynamic_env is None:
        return []
    return [
        f"envOverrides {k} is not in the template's policy.dynamicEnv"
        for k in sorted(set(overrides) - policy.dynamic_env)
    ]


def account_env_findings(account_keys: Iterable[str], policy: TemplatePolicy) -> list[str]:
    if policy.allowed_account_env is None:
        return []
    extra = sorted(set(account_keys) - policy.allowed_account_env)
    return [f"account env var {k} is injected into every instance" for k in extra]



def parse_docker_options(options: str | None) -> tuple[dict[str, str], list[int]]:
    """Split a Vast.ai docker-options string ("-e K=V -p 8080:8080") into env and ports."""
    env: dict[str, str] = {}
    ports: list[int] = []
    if not options:
        return env, ports
    try:
        tokens = shlex.split(options)
    except ValueError:
        tokens = options.split()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-e" and i + 1 < len(tokens):
            key, _, value = tokens[i + 1].partition("=")
            env[key] = value
            i += 2
            continue
        if tok == "-p" and i + 1 < len(tokens):
            container = tokens[i + 1].rsplit(":", 1)[-1].split("/", 1)[0]
            if container.isdigit():
                ports.append(int(container))
            i += 2
            continue
        i += 1
    return env, sorted(set(ports))


def _image_of(raw: Mapping[str, Any]) -> str | None:
    image = raw.get("image")
    tag = raw.get("tag")
    if image and tag and ":" not in str(image).rsplit("/", 1)[-1]:
        return f"{image}:{tag}"
    return image


def normalize_readback(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The comparable shape of a template as Vast.ai returns it."""
    env, ports = parse_docker_options(raw.get("env"))
    disk = raw.get("recommended_disk_space", raw.get("disk_space"))
    return {
        "image": _image_of(raw),
        "runtype": raw.get("runtype") or ("ssh" if raw.get("use_ssh") else "args"),
        "disk_gb": float(disk) if disk is not None else None,
        "env": env,
        "ports": ports,
        "onstart": (raw.get("onstart") or None),
        "private": bool(raw.get("private", True)),
        "registry": raw.get("docker_login_repo") or None,
    }


def normalize_request(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """The comparable shape of ``VastClient.create_template`` keyword arguments."""
    login = kwargs.get("image_login") or ""
    return {
        "image": kwargs.get("image"),
        "runtype": kwargs.get("runtype") or "ssh",
        "disk_gb": float(kwargs.get("disk_gb") or 0),
        "env": {k: "" if v is None else str(v) for k, v in (kwargs.get("env") or {}).items()},
        "ports": sorted({int(p) for p in kwargs.get("ports") or []}),
        "onstart": kwargs.get("onstart") or None,
        "private": bool(kwargs.get("private", True)),
        "registry": login.split(" ", 1)[0] or None,
    }


def spec_hash(normalized: Mapping[str, Any]) -> str:
    """sha256 over the normalized template. Env values are inside, so never log the input."""
    blob = json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def drift(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> list[str]:
    """Fields that differ, named without their values (env values may be secret)."""
    out = []
    for field in sorted(set(expected) | set(actual)):
        want, got = expected.get(field), actual.get(field)
        if field == "env":
            want, got = dict(want or {}), dict(got or {})
            out += [f"env {k} missing on Vast.ai" for k in sorted(set(want) - set(got))]
            out += [f"env {k} not declared in the template" for k in sorted(set(got) - set(want))]
            out += [f"env {k} differs" for k in sorted(set(want) & set(got)) if want[k] != got[k]]
        elif field == "runtype" and {want, got} <= {"ssh", "ssh_proxy", "ssh_direct"}:
            continue  # Vast.ai reports any ssh flavour as use_ssh
        elif want != got:
            out.append(f"{field} differs")
    return out

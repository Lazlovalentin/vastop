"""Contract of a versioned Vast.ai template, shared by CI and the operator.

CI publishes the private template ``<name>-v<version>``. The operator finds it
at Vast.ai by that exact name and the trusted creator id; there is no other
list of releases. Both sides reduce the template to the same configuration and
the same fingerprint, CI from the manifest and the operator from the readback.

This file is the same in both repositories and uses the standard library only.
After a change copy it, together with ``template_releases.json`` of the tests;
a test in each repository compares the checksum.

Problems name keys, never values: a value can be a secret that does not belong
there in the first place.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

RUNTYPES = ("args", "ssh")
# Env the operator sets itself at launch, such as enrollment data.
RESERVED_ENV_PREFIX = "VASTOP_"

_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
# Exact versions only: no "v", ranges, "latest", prerelease or leading zeros.
_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_VERSION_SUFFIX_RE = re.compile(r"-v[0-9]+([.-][0-9]+)*$")
_REPOSITORY_RE = re.compile(r"[a-z0-9][a-z0-9.-]*(:[0-9]+)?(/[a-z0-9][a-z0-9._-]*)+")
_IMAGE_RE = re.compile(r"(?P<repository>[^@\s]+):(?P<tag>[\w][\w.-]{0,127})@sha256:[0-9a-f]{64}")
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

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

# HF_TOKEN is the one account-level env var: Vast.ai sets it in every rental.
_SETS_ACCOUNT_ENV_RE = re.compile(r"\bHF_TOKEN=")

_MANIFEST_FIELDS = {
    "name", "version", "image", "privateImage", "runtype", "diskGB", "ports", "env", "onstart",
}
_READBACK_FIELDS = {
    "id", "hash_id", "name", "creator_id", "private", "image", "runtype",
    "recommended_disk_space", "env", "onstart", "docker_login_repo",
}
# Fields of a Vast.ai template that change a rental and that no manifest sets.
_UNUSED_READBACK_FIELDS = ("args_str", "command", "vm", "volume_info")


class ReleaseError(ValueError):
    """A reference, manifest or template breaks the contract.

    ``reason`` is the condition the operator reports.
    """

    def __init__(self, problems: Iterable[str], reason: str = "TemplateRejected") -> None:
        self.problems = list(problems)
        self.reason = reason
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class Template:
    """A checked template as Vast.ai stores it. Holds no registry credentials."""

    name: str
    id: int
    hash_id: str
    creator_id: int
    config: dict[str, Any]

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.name, self.config)


def full_name(name: Any, version: Any) -> str:
    """``media-5090`` and ``0.0.1`` give ``media-5090-v0.0.1``."""
    problems = []
    if isinstance(name, str) and _VERSION_SUFFIX_RE.search(name):
        problems.append("name must not contain the version")
    elif not _matches(name, _NAME_RE):
        problems.append("name must be lowercase letters, digits and dashes, at most 63")
    if not _matches(version, _VERSION_RE):
        problems.append("version must be exactly MAJOR.MINOR.PATCH, for example 0.0.1")
    if problems:
        raise ReleaseError(problems)
    return f"{name}-v{version}"


def config_from_manifest(manifest: Mapping[str, Any], image: str) -> dict[str, Any]:
    """The configuration CI registers.

    ``image`` is the pushed image, ``<repository>:<tag>@sha256:<digest>``; the
    manifest names only the repository.
    """
    problems = [f"unknown field {field}" for field in sorted(set(manifest) - _MANIFEST_FIELDS)]
    repository = manifest.get("image")
    if not _matches(repository, _REPOSITORY_RE):
        problems.append("image must be <registry>/<repository> without a tag")
    else:
        match = _IMAGE_RE.fullmatch(image)
        if match is None or match["repository"] != repository:
            problems.append("the pushed image is not <image of the manifest>:<tag>@sha256:<digest>")
    private_image = manifest.get("privateImage", False)
    if not isinstance(private_image, bool):
        problems.append("privateImage must be true or false")
    config = {
        "image": image,
        "runtype": manifest.get("runtype", "ssh"),
        "disk_gb": manifest.get("diskGB"),
        "env": manifest.get("env") or {},
        "ports": manifest.get("ports") or [],
        "onstart": manifest.get("onstart"),
        "registry": str(repository).split("/", 1)[0] if private_image else None,
    }
    problems += config_problems(config)
    if problems:
        raise ReleaseError(problems)
    return {**config, "ports": sorted(config["ports"])}


def config_problems(config: Mapping[str, Any]) -> list[str]:
    problems = []
    if not _matches(config["image"], _IMAGE_RE):
        problems.append("image must be <repository>:<tag>@sha256:<digest>")
    if config["runtype"] not in RUNTYPES:
        problems.append(f"runtype must be one of {', '.join(RUNTYPES)}")
    if not _is_int(config["disk_gb"], 1, 100_000):
        problems.append("disk must be a whole number of GB")
    ports = config["ports"]
    if not isinstance(ports, list) or not all(_is_int(p, 1, 65535) for p in ports):
        problems.append("ports must be a list of port numbers")
    elif len(set(ports)) != len(ports):
        problems.append("ports has duplicates")
    onstart = config["onstart"]
    if onstart is not None and not (isinstance(onstart, str) and onstart.strip()):
        problems.append("onstart must not be empty; leave it out instead")
    if config["runtype"] == "args" and onstart is None:
        problems.append("runtype args needs onstart: the image's own command is not run")
    if isinstance(onstart, str) and _looks_secret("", onstart):
        problems.append("onstart contains a credential")
    if isinstance(onstart, str) and _SETS_ACCOUNT_ENV_RE.search(onstart):
        problems.append("onstart sets HF_TOKEN; it comes from the account")
    return problems + env_problems(config["env"])


def env_problems(env: Any) -> list[str]:
    if not isinstance(env, Mapping):
        return ["env must be a mapping"]
    problems = []
    for key, value in sorted(env.items(), key=lambda item: str(item[0])):
        if not _matches(key, _ENV_KEY_RE):
            # Not repeated: "KEY=value" pasted as a name would show the value.
            problems.append("env has a name that is not valid")
        elif not isinstance(value, str):
            problems.append(f"env {key} must be a string; put quotes around it")
        elif re.search(r"[\s'\"\\]", value):
            # Vast.ai keeps env as one string of docker options.
            problems.append(f"env {key} contains whitespace, a quote or a backslash")
        elif key.startswith(RESERVED_ENV_PREFIX):
            problems.append(f"env {key} is reserved for the operator")
        elif _looks_secret(key, value):
            problems.append(f"env {key} looks like a credential")
    return problems


def _matches(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _is_int(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _looks_secret(key: str, value: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key.upper())) or any(
        pattern.search(value) for pattern in _SECRET_VALUE_RES
    )


def secret_env_keys(env: Mapping[str, Any]) -> list[str]:
    """Env keys whose name or value looks like a credential. Values never leave."""
    return sorted(
        key for key, value in env.items()
        if _looks_secret(key, "" if value is None else str(value))
    )


def spec_hash(content: Mapping[str, Any]) -> str:
    """sha256 over canonical JSON. Env values are inside, so never log the input."""
    blob = json.dumps(content, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def fingerprint(template_name: str, config: Mapping[str, Any]) -> str:
    """Identity of the content of one version, independent of Vast.ai ids."""
    return "sha256:" + spec_hash({"contract": 1, "name": template_name, "config": config})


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


def search_query(template_name: str, creator_id: int) -> dict[str, Any]:
    return {"name": {"eq": template_name}, "creator_id": {"eq": creator_id}}


def select_template(
    rows: Iterable[Mapping[str, Any]], template_name: str, creator_id: int
) -> Template:
    """The one template with this name and creator in a complete search result.

    The filter ran at Vast.ai; every row is checked again. A row of somebody
    else is never a candidate. Two of ours are an error, not a choice.
    """
    named = [row for row in rows if row.get("name") == template_name]
    ours = {row.get("id"): row for row in named if row.get("creator_id") == creator_id}
    if not named:
        raise ReleaseError([f"Vast.ai has no template {template_name}"], "TemplateNotFound")
    if not ours:
        raise ReleaseError([f"template {template_name} belongs to another account"])
    if len(ours) > 1:
        raise ReleaseError(
            [f"Vast.ai has {len(ours)} templates {template_name}"], "TemplateAmbiguous"
        )
    return _read_template(next(iter(ours.values())))


def _read_template(row: Mapping[str, Any]) -> Template:
    missing = sorted(_READBACK_FIELDS - set(row))
    if missing:
        raise ReleaseError([f"Vast.ai did not return {', '.join(missing)}"])
    problems = []
    if not _is_int(row["id"], 1, 2**63) or not _matches(row["hash_id"], re.compile(r"\w{8,64}")):
        problems.append("template has no usable id and hash")
    if row["private"] is not True:
        problems.append("template is not private")
    problems += [f"template sets {field}" for field in _UNUSED_READBACK_FIELDS if row.get(field)]
    env, ports, option_problems = _read_docker_options(row["env"] or "")
    disk = row["recommended_disk_space"]
    config = {
        "image": row["image"],
        "runtype": row["runtype"],
        "disk_gb": int(disk) if isinstance(disk, float) and disk.is_integer() else disk,
        "env": env,
        "ports": sorted(ports),
        "onstart": row["onstart"] or None,
        "registry": row["docker_login_repo"] or None,
    }
    problems += option_problems + config_problems(config)
    if problems:
        raise ReleaseError(problems)
    return Template(
        name=row["name"], id=row["id"], hash_id=row["hash_id"], creator_id=row["creator_id"],
        config=config,
    )


def _read_docker_options(options: str) -> tuple[dict[str, str], list[int], list[str]]:
    """Read ``-e K=V -p 80:80``. Any other docker option is a problem, not noise."""
    env: dict[str, str] = {}
    ports: list[int] = []
    problems = []
    try:
        tokens = shlex.split(options)
    except ValueError:
        return env, ports, ["docker options have unbalanced quotes"]
    for flag, value in zip(tokens[::2], [*tokens[1::2], ""], strict=False):
        key, _, content = value.partition("=")
        host, _, container = value.partition(":")
        if flag == "-e" and "=" in value and key not in env:
            env[key] = content
        elif flag == "-p" and host == container and host.isdecimal():
            ports.append(int(host))
        else:
            problems.append("docker options have something other than unique -e K=V and -p N:N")
    return env, ports, problems[:1]

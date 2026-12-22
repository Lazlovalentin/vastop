"""What the operator accepts as a versioned template, from its own configuration.

A manifest names a role and a version; it can neither choose the trusted owner
nor loosen a rule here. There are no versions or hashes: Vast.ai is the only
list of releases.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

DEFAULT_ACCOUNT = "default"


@dataclass(frozen=True)
class RolePolicy:
    """Limits for one template name.

    ``onstart`` and ``env`` limit the template; None = CI decides. A command is
    listed as its exact text or as ``sha256:<hex>`` of it. ``onstart_overrides``
    and ``env_overrides`` (exact values per key) are all that a manifest may
    change; by default that is nothing.
    """

    images: frozenset[str]
    onstart: frozenset[str] | None = None
    env: frozenset[str] | None = None
    onstart_overrides: frozenset[str] = frozenset()
    env_overrides: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # Account-level env vars the role cannot work without.
    required_account_env: frozenset[str] = frozenset()
    # Give every rental of the role a one-time token for a worker certificate.
    enrollment: bool = False

    def problems(self, config: Mapping[str, Any]) -> list[str]:
        """What the policy forbids in a template; names keys, never values."""
        problems = []
        if config["image"].split("@", 1)[0].rpartition(":")[0] not in self.images:
            problems.append("the image repository is not allowed for this role")
        onstart = config["onstart"]
        if onstart and self.onstart is not None and not _listed(onstart, self.onstart):
            problems.append("the onstart command is not allowed for this role")
        if self.env is not None:
            extra = sorted(set(config["env"]) - self.env)
            problems += [f"env {key} is not allowed for this role" for key in extra]
        return problems

    def override_problems(self, onstart: str | None, env: Mapping[str, Any]) -> list[str]:
        problems = []
        if onstart is not None and not _listed(onstart, self.onstart_overrides):
            problems.append("onstartOverride is not allowed for this role")
        for key, value in sorted(env.items()):
            if key not in self.env_overrides:
                problems.append(f"envOverrides {key} is not allowed for this role")
            elif value not in self.env_overrides[key]:
                problems.append(f"envOverrides {key} has a value that is not allowed")
        return problems


def _listed(command: str, allowed: frozenset[str]) -> bool:
    digest = "sha256:" + hashlib.sha256(command.encode()).hexdigest()
    return bool({command, digest} & allowed)


@dataclass(frozen=True)
class ReleasePolicy:
    """``creator_ids`` maps an account to the owner of its templates. An account
    is the Secret of ``apiKeySecretRef`` as ``<namespace>/<name>``, or
    ``default`` for the operator's own key. ``version`` is part of every launch
    revision: raising it replaces all rentals of versioned templates.
    ``account_env`` are the only account-level env vars that may exist."""

    version: int = 1
    account_env: frozenset[str] = frozenset()
    creator_ids: Mapping[str, int] = field(default_factory=dict)
    roles: Mapping[str, RolePolicy] = field(default_factory=dict)

    @classmethod
    def from_json(cls, text: str) -> ReleasePolicy:
        """Raises ValueError: a policy that is not understood must not start."""
        raw = _mapping(json.loads(text or "{}"), "policy", {"version", "accountEnv", "creatorIds", "roles"})
        version = raw.get("version", 1)
        if type(version) is not int:
            raise ValueError("release policy: version must be a number")
        creator_ids = _mapping(raw.get("creatorIds") or {}, "creatorIds")
        for account, creator in creator_ids.items():
            if type(creator) is not int or creator < 1:
                raise ValueError(f"release policy: creatorIds.{account} must be a positive number")
        account_env = _strings(raw.get("accountEnv") or [], "accountEnv")
        roles = {
            name: _role(name, value)
            for name, value in _mapping(raw.get("roles") or {}, "roles").items()
        }
        for name, role in roles.items():
            if role.required_account_env - account_env:
                raise ValueError(
                    f"release policy: roles.{name}.requiredAccountEnv is not in accountEnv"
                )
        return cls(
            version=version, account_env=account_env, creator_ids=creator_ids, roles=roles
        )

    def creator_id(self, spec: Mapping[str, Any], namespace: str) -> int | None:
        ref = spec.get("apiKeySecretRef")
        return self.creator_ids.get(f"{namespace}/{ref['name']}" if ref else DEFAULT_ACCOUNT)


def _role(name: str, value: Any) -> RolePolicy:
    where = f"roles.{name}"
    raw = _mapping(value, where, {
        "images", "onstart", "env", "onstartOverrides", "envOverrides", "requiredAccountEnv",
        "enrollment",
    })
    images = _strings(raw.get("images"), f"{where}.images")
    if not images:
        raise ValueError(f"release policy: {where}.images must not be empty")
    enrollment = raw.get("enrollment", False)
    if not isinstance(enrollment, bool):
        raise ValueError(f"release policy: {where}.enrollment must be true or false")
    return RolePolicy(
        images=images,
        enrollment=enrollment,
        onstart=_strings(raw["onstart"], f"{where}.onstart") if "onstart" in raw else None,
        env=_strings(raw["env"], f"{where}.env") if "env" in raw else None,
        onstart_overrides=_strings(
            raw.get("onstartOverrides") or [], f"{where}.onstartOverrides"
        ),
        required_account_env=_strings(
            raw.get("requiredAccountEnv") or [], f"{where}.requiredAccountEnv"
        ),
        env_overrides={
            key: _strings(values, f"{where}.envOverrides.{key}")
            for key, values in _mapping(
                raw.get("envOverrides") or {}, f"{where}.envOverrides"
            ).items()
        },
    )


def _mapping(value: Any, where: str, known: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"release policy: {where} must be a mapping")
    unknown = sorted(set(value) - known) if known is not None else []
    if unknown:
        raise ValueError(f"release policy: {where} has unknown field {', '.join(unknown)}")
    return value


def _strings(value: Any, where: str) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"release policy: {where} must be a list of strings")
    return frozenset(value)

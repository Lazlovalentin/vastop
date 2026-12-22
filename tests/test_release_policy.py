"""The operator's own rules for versioned templates, and how the chart passes them."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from vastai_operator.config import OperatorConfig
from vastai_operator.release_policy import ReleasePolicy, RolePolicy

CHART = Path(__file__).resolve().parents[1] / "deploy/helm/vastai-operator"


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        ([], "policy must be a mapping"),
        ({"creators": {}}, "unknown field creators"),
        ({"creatorIds": {"default": "1"}}, "creatorIds.default"),
        ({"creatorIds": {"default": True}}, "creatorIds.default"),
        ({"creatorIds": {"default": 0}}, "creatorIds.default"),
        ({"creatorIds": [1]}, "creatorIds must be a mapping"),
        ({"roles": {"m": None}}, "roles.m must be a mapping"),
        ({"roles": {"m": {}}}, "roles.m.images"),
        ({"roles": {"m": {"images": []}}}, "must not be empty"),
        ({"roles": {"m": {"images": "x"}}}, "list of strings"),
        ({"roles": {"m": {"images": ["x"], "env": [1]}}}, "roles.m.env"),
        ({"roles": {"m": {"images": ["x"], "onstart": None}}}, "roles.m.onstart"),
        ({"roles": {"m": {"images": ["x"], "versions": []}}}, "unknown field versions"),
        ({"roles": {"m": {"images": ["x"], "envOverrides": ["K"]}}}, "envOverrides must be"),
        ({"roles": {"m": {"images": ["x"], "envOverrides": {"K": "1"}}}}, "envOverrides.K"),
        ({"version": "2"}, "version must be a number"),
        ({"accountEnv": "HF_TOKEN"}, "accountEnv must be a list"),
        ({"roles": {"m": {"images": ["x"], "requiredAccountEnv": ["HF_TOKEN"]}}},
         "requiredAccountEnv is not in accountEnv"),
    ],
)
def test_policy_that_is_not_understood_stops_the_operator(policy: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ReleasePolicy.from_json(json.dumps(policy))


def test_command_is_allowed_by_text_or_digest() -> None:
    digest = "sha256:" + hashlib.sha256(b"/app/b.sh").hexdigest()
    listed = frozenset({"/app/a.sh", digest})
    role = RolePolicy(images=frozenset({"r/x"}), onstart=listed, onstart_overrides=listed)
    for command, allowed in (("/app/a.sh", True), ("/app/b.sh", True), ("/app/a.sh -x", False)):
        assert (role.override_problems(command, {}) == []) is allowed
        config = {"image": "r/x:v1@sha256:0", "onstart": command, "env": {}}
        assert (role.problems(config) == []) is allowed


def test_overrides_are_refused_unless_listed() -> None:
    nothing = RolePolicy(images=frozenset({"r/x"}))
    assert nothing.override_problems("/app/a.sh", {"K": "s3cret"}) == [
        "onstartOverride is not allowed for this role", "envOverrides K is not allowed for this role",
    ]
    role = RolePolicy(images=frozenset({"r/x"}), env_overrides={"K": frozenset({"1"})})
    assert role.override_problems(None, {"K": "1"}) == []
    assert role.override_problems(None, {"K": "s3cret"}) == [
        "envOverrides K has a value that is not allowed"
    ]


@pytest.mark.parametrize("image", ["r.io/x", "r.io/x-other:v1@sha256:0", "evil/r.io/x:v1@sha256:0"])
def test_image_repository_must_match_exactly(image: str) -> None:
    role = RolePolicy(images=frozenset({"r.io/x"}))
    assert role.problems({"image": image, "onstart": None, "env": {}})
    assert not role.problems({"image": "r.io/x:v1@sha256:0", "onstart": None, "env": {}})


def test_templates_are_preserved_unless_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VAST_TEMPLATE_MODE")
    assert OperatorConfig.from_env().preserve_templates
    monkeypatch.setenv("VAST_TEMPLATE_MODE", "manage")
    assert not OperatorConfig.from_env().preserve_templates
    monkeypatch.setenv("VAST_TEMPLATE_MODE", "Preserve")
    with pytest.raises(ValueError, match="VAST_TEMPLATE_MODE"):
        OperatorConfig.from_env()


def _operator_env(*args: str) -> dict[str, str]:
    rendered = subprocess.run(
        ["helm", "template", "op", str(CHART), "-s", "templates/deployment.yaml", *args],
        capture_output=True, text=True, check=True,
    ).stdout
    (container,) = yaml.safe_load(rendered)["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value", "") for e in container["env"]}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
def test_chart_passes_the_policy(tmp_path: Path) -> None:
    env = _operator_env()
    assert env["VAST_TEMPLATE_MODE"] == "preserve"
    assert ReleasePolicy.from_json(env["VAST_RELEASE_POLICY"]) == ReleasePolicy()

    values = {"releasePolicy": {
        "creatorIds": {"default": 12345678, "production/other": 7},
        "version": 3,
        "roles": {"m": {"images": ["r.io/x"], "onstartOverrides": ['echo "a" && b\n']}},
    }}
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values))
    policy = ReleasePolicy.from_json(_operator_env("-f", str(path))["VAST_RELEASE_POLICY"])
    assert policy.creator_id({}, "production") == 12345678
    assert policy.creator_id({"apiKeySecretRef": {"name": "other"}}, "production") == 7
    assert policy.creator_id({"apiKeySecretRef": {"name": "other"}}, "default") is None
    assert policy.version == 3
    assert policy.roles["m"].override_problems('echo "a" && b\n', {}) == []

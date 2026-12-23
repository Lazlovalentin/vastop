"""template_policy: findings, normalization of payload and readback, drift."""

from __future__ import annotations

from typing import Any

import pytest

from vastai_operator.template_policy import (
    TemplatePolicy,
    account_env_findings,
    drift,
    image_findings,
    normalize_readback,
    normalize_request,
    override_findings,
    parse_docker_options,
    secret_env_keys,
    spec_findings,
    spec_hash,
)
from vastai_operator.vast_client import VastClient

DEFAULT = TemplatePolicy()


# ---------- images ----------


@pytest.mark.parametrize(
    ("image", "bad"),
    [
        ("registry.example.com/team/worker:v1.2.3", False),
        ("worker:v1", False),
        ("localhost:5000/worker:v1", False),
        ("registry.example.com/worker@sha256:" + "a" * 64, False),
        ("registry.example.com/worker:latest", True),
        ("registry.example.com/worker", True),
        ("localhost:5000/worker", True),  # the port is not a tag
        ("worker", True),
        ("", True),
    ],
)
def test_image_tags(image: str, bad: bool) -> None:
    assert bool(image_findings(image, DEFAULT)) is bad


def test_mutable_tag_allowed_by_policy() -> None:
    assert image_findings("worker:latest", TemplatePolicy(allow_mutable_tag=True)) == []


# ---------- credentials in env ----------


@pytest.mark.parametrize(
    "key",
    [
        "REDIS_PASSWORD",
        "HF_TOKEN",
        "SECRET_KEY",
        "AWS_ACCESS_KEY_ID",
        "OPENAI_API_KEY",
        "REDIS_CLIENT_KEY",
        "TUNNEL_TOKEN",
        "GATEWAY_HMAC",
        "db_password",
    ],
)
def test_secret_like_keys(key: str) -> None:
    assert secret_env_keys({key: "x"}) == [key]


@pytest.mark.parametrize(
    "value",
    [
        "redis://:s3cret@10.0.0.1:6379/0",
        "postgres://user:pw@db:5432/x",
        "-----BEGIN RSA PRIVATE KEY-----\nabc",
        "-----BEGIN PRIVATE KEY-----",
        "Bearer abcdefghijklmnopqrstuvwxyz012345",
        "AKIAABCDEFGHIJKLMNOP",
        "hf_" + "a" * 34,
        "ghp_" + "b" * 36,
        "dop_v1_" + "c" * 64,
    ],
)
def test_secret_like_values_under_harmless_keys(value: str) -> None:
    assert secret_env_keys({"SETTING": value}) == ["SETTING"]


@pytest.mark.parametrize(
    "value",
    [
        "redis://10.0.0.1:6379/0",
        "https://enroll.example.com",
        "/app/models/onnx-v1.json",
        "onnx-fallback",
        "http2",
        "0",
        "",
    ],
)
def test_ordinary_values_pass(value: str) -> None:
    assert secret_env_keys({"SETTING": value}) == []


def test_findings_never_contain_values() -> None:
    spec = {
        "image": "w:v1",
        "env": {"REDIS_URL": "redis://:hunter2@h:6379", "TOKEN": "zzz"},
        "imageLogin": "reg user hunter2",
    }
    text = " ".join(spec_findings(spec, DEFAULT))
    assert "hunter2" not in text and "zzz" not in text
    assert "REDIS_URL" in text and "TOKEN" in text and "imageLogin" in text


def test_secret_env_allowed_by_policy() -> None:
    spec = {"image": "w:v1", "env": {"TOKEN": "x"}}
    assert spec_findings(spec, TemplatePolicy(allow_secret_env=True)) == []


# ---------- allowlists ----------


def test_undeclared_env_and_ports() -> None:
    policy = TemplatePolicy(allowed_env=frozenset({"A"}), allowed_ports=frozenset({8080}))
    found = spec_findings(
        {"image": "w:v1", "env": {"A": "1", "B": "2"}, "ports": [8080, 22]}, policy
    )
    assert found == ["env B is not in policy.allowedEnv", "port 22 is not in policy.allowedPorts"]


def test_whitespace_in_env_value_is_reported() -> None:
    found = spec_findings({"image": "w:v1", "env": {"MSG": "hello world"}}, DEFAULT)
    assert found == ["env MSG value contains whitespace; Vast.ai splits the docker options on it"]


def test_dynamic_env_allowlist() -> None:
    policy = TemplatePolicy(dynamic_env=frozenset({"LAUNCH_ID", "BOOTSTRAP_TOKEN"}))
    assert override_findings({"LAUNCH_ID": "1"}, policy) == []
    assert override_findings({"LAUNCH_ID": "1", "IMAGE": "x"}, policy) == [
        "envOverrides IMAGE is not in the template's policy.dynamicEnv"
    ]
    assert override_findings({"ANY": "x"}, DEFAULT) == [], "no allowlist = anything goes"


def test_account_env_inheritance() -> None:
    policy = TemplatePolicy(allowed_account_env=frozenset({"OBS_PROFILE"}))
    keys = ["OBS_PROFILE", "REDIS_PASSWORD", "SECRET_KEY"]
    assert account_env_findings(keys, policy) == [
        "account env var REDIS_PASSWORD is injected into every instance",
        "account env var SECRET_KEY is injected into every instance",
    ]
    assert account_env_findings(keys, DEFAULT) == []


def test_policy_from_spec() -> None:
    policy = TemplatePolicy.from_spec(
        {
            "policy": {
                "enforce": True,
                "allowedEnv": ["A"],
                "allowedPorts": [8080],
                "dynamicEnv": [],
                "allowedAccountEnv": ["X"],
            }
        }
    )
    assert policy.enforce
    assert policy.allowed_env == frozenset({"A"})
    assert policy.allowed_ports == frozenset({8080})
    assert policy.dynamic_env == frozenset(), "an empty list forbids every override"
    assert TemplatePolicy.from_spec({}) == DEFAULT


# ---------- normalization ----------


def test_parse_docker_options() -> None:
    env, ports = parse_docker_options("-e A=1 -e B=x=y -p 8080:8080 -p 9000:9001/udp -e C=")
    assert env == {"A": "1", "B": "x=y", "C": ""}
    assert ports == [8080, 9001]
    assert parse_docker_options(None) == ({}, [])
    assert parse_docker_options("-e 'unterminated") == ({"'unterminated": ""}, [])


def _kwargs(**over: Any) -> dict[str, Any]:
    base = {
        "name": "t",
        "image": "reg.example.com/w:v1",
        "runtype": "args",
        "disk_gb": 64,
        "env": {"ROLE": "onnx", "PORT": "8080"},
        "ports": [8080],
        "onstart": "/app/start.sh",
        "description": None,
        "private": True,
        "image_login": "reg.example.com user pass",
    }
    base.update(over)
    return base


def _readback(kwargs: dict[str, Any], **over: Any) -> dict[str, Any]:
    """What Vast.ai returns for a template created from ``kwargs``."""
    repo, _, tag = kwargs["image"].rpartition(":")
    row = {
        "hash_id": "h",
        "id": 1,
        "name": kwargs["name"],
        "image": kwargs["image"],
        "repo": repo,
        "tag": tag,
        "env": VastClient._build_env_string(kwargs["env"], kwargs["ports"]),
        "onstart": kwargs["onstart"],
        "runtype": kwargs["runtype"],
        "use_ssh": kwargs["runtype"] == "ssh",
        "recommended_disk_space": float(kwargs["disk_gb"]),
        "private": kwargs["private"],
        "docker_login_repo": "reg.example.com",
        "docker_login_user": "user",
        "docker_login_pass": "pass",
    }
    row.update(over)
    return row


def test_readback_of_what_we_sent_has_no_drift() -> None:
    kwargs = _kwargs()
    assert drift(normalize_request(kwargs), normalize_readback(_readback(kwargs))) == []


def test_readback_image_without_tag_field_joins_repo_and_tag() -> None:
    kwargs = _kwargs()
    row = _readback(kwargs, image="reg.example.com/w", tag="v1")
    assert normalize_readback(row)["image"] == "reg.example.com/w:v1"


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"image": "reg.example.com/w:v2"}, "image differs"),
        ({"onstart": "/other.sh"}, "onstart differs"),
        ({"recommended_disk_space": 32.0}, "disk_gb differs"),
        ({"private": False}, "private differs"),
        ({"runtype": "jupyter", "use_ssh": True}, "runtype differs"),
        ({"docker_login_repo": None}, "registry differs"),
        ({"env": "-e ROLE=onnx -p 8080:8080"}, "env PORT missing on Vast.ai"),
        (
            {"env": "-e ROLE=onnx -e PORT=8080 -e LEAK=1 -p 8080:8080"},
            "env LEAK not declared in the template",
        ),
        ({"env": "-e ROLE=other -e PORT=8080 -p 8080:8080"}, "env ROLE differs"),
        ({"env": "-e ROLE=onnx -e PORT=8080"}, "ports differs"),
    ],
)
def test_drift_names_the_field_not_the_value(over: dict[str, Any], field: str) -> None:
    kwargs = _kwargs()
    found = drift(normalize_request(kwargs), normalize_readback(_readback(kwargs, **over)))
    assert field in found
    assert all("pass" not in f for f in found)


def test_ssh_flavours_are_equivalent() -> None:
    kwargs = _kwargs(runtype="ssh")
    assert (
        drift(normalize_request(kwargs), normalize_readback(_readback(kwargs, runtype="ssh_proxy")))
        == []
    )


def test_spec_hash_is_stable_and_sensitive() -> None:
    a = spec_hash(normalize_request(_kwargs()))
    assert a == spec_hash(normalize_request(_kwargs(env={"PORT": "8080", "ROLE": "onnx"})))
    assert a != spec_hash(normalize_request(_kwargs(image="reg.example.com/w:v2")))
    assert a != spec_hash(normalize_request(_kwargs(env={"ROLE": "onnx", "PORT": "8081"})))
    assert len(a) == 64


def test_docker_options_the_operator_does_not_know_are_skipped() -> None:
    env, ports = parse_docker_options("--gpus all -e A=1 -p 70000-70010:x -p 80:8080/udp -e")
    assert env == {"A": "1"}
    assert ports == [8080]

"""Which Secrets the chart lets the operator read."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART = Path(__file__).resolve().parents[1] / "deploy/helm/vastai-operator"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")


def _secret_scopes(*args: str) -> set[str]:
    """"*" for a cluster-wide rule, else the namespace of the Role."""
    rendered = subprocess.run(
        ["helm", "template", "op", str(CHART), "-n", "sys", "-s", "templates/rbac.yaml", *args],
        capture_output=True, text=True, check=True,
    ).stdout
    scopes: set[str] = set()
    for doc in filter(None, yaml.safe_load_all(rendered)):
        rules: list[dict[str, Any]] = doc.get("rules") or []
        if any("secrets" in rule["resources"] for rule in rules):
            assert all(r["verbs"] == ["get"] for r in rules if "secrets" in r["resources"])
            scopes.add("*" if doc["kind"] == "ClusterRole" else doc["metadata"]["namespace"])
    return scopes


def test_secrets_are_readable_everywhere_by_default() -> None:
    assert _secret_scopes() == {"*"}


def test_secret_namespaces_replace_the_cluster_wide_rule() -> None:
    assert _secret_scopes("--set", "rbac.secretNamespaces={production,sys}") == {"production", "sys"}


# ---------- worker certificates ----------

ENROLLMENT = (
    "--set", "enrollment.enabled=true", "--set", "enrollment.url=https://enroll.example.com",
    "--set", "enrollment.trustDomain=gpu.example.com", "--set", "enrollment.tlsSecretName=tls",
)
SCOPED = ("--set", "rbac.secretNamespaces={production}")


def _chart(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "op", str(CHART), "-n", "sys", *args], capture_output=True, text=True
    )


def _granted(docs: list[dict[str, Any]]) -> dict[str, dict[str, list[str]]]:
    """Per ServiceAccount: what it may do in the namespace vast-enrollment."""
    rules = {(d["kind"], d["metadata"]["name"]): d["rules"] for d in docs if "rules" in d}
    granted: dict[str, dict[str, list[str]]] = {}
    for doc in docs:
        if doc["kind"] != "RoleBinding" or doc["metadata"]["namespace"] != "vast-enrollment":
            continue
        ref, (subject,) = doc["roleRef"], doc["subjects"]
        granted[f"{subject['namespace']}/{subject['name']}"] = {
            resource: rule["verbs"]
            for rule in rules[(ref["kind"], ref["name"])] for resource in rule["resources"]
        }
    return granted


def _expected(operator: str) -> dict[str, dict[str, list[str]]]:
    return {
        operator: {"vastenrollments": ["create", "get", "list", "patch", "delete"]},
        "vast-enrollment/enrollment": {
            "vastenrollments": ["get"], "vastenrollments/status": ["patch"]},
    }


def test_enrollment_is_opt_in() -> None:
    assert "enrollment" not in _chart().stdout.lower()


def test_enrollment_rights_are_narrow() -> None:
    docs = [d for d in yaml.safe_load_all(_chart(*ENROLLMENT, *SCOPED).stdout) if d]
    assert _granted(docs) == _expected("sys/op-vastai-operator")
    operator, service = (d for d in docs if d["kind"] == "Deployment")
    if operator["metadata"]["namespace"] != "sys":
        operator, service = service, operator
    env = {e["name"]: e.get("value") for e in
           operator["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["VAST_ENROLLMENT_URL"] == "https://enroll.example.com"
    pod = service["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "enrollment"
    assert "VAST_API_KEY" not in str(pod)


def test_raw_manifests_grant_the_same() -> None:
    root = CHART.parents[1]
    docs = [d for name in ("rbac.yaml", "enrollment.yaml")
            for d in yaml.safe_load_all((root / name).read_text()) if d]
    assert _granted(docs) == _expected("vastai-operator-system/vastai-operator")


@pytest.mark.parametrize("scope", [(), ("--set", "rbac.secretNamespaces={vast-enrollment}")])
def test_operator_must_not_read_the_ca_key(scope: tuple[str, ...]) -> None:
    result = _chart(*ENROLLMENT, *scope)
    assert result.returncode != 0
    assert "read the CA key" in result.stderr

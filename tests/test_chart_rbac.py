"""Which Secrets the chart lets the operator read."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from vastai_operator.cloudflare.settings import CloudflareSettings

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


# ---------- Cloudflare Tunnels ----------

CLOUDFLARE = (
    *ENROLLMENT, "--set", "cloudflare.enabled=true", "--set", "cloudflare.zone=example.com",
    "--set-string", f"cloudflare.accountId={'a' * 32}",
    "--set-string", f"cloudflare.zoneId={'b' * 32}",
    "--set", "cloudflare.existingSecret=cf-token", "--set", "cloudflare.roles.media.port=8000",
)


def _rights(docs: list[dict[str, Any]], account: str) -> dict[str, list[str]]:
    """What a ServiceAccount may do, over all its roles."""
    rules = {(d["kind"], d["metadata"]["name"]): d["rules"] for d in docs if "rules" in d}
    return {
        resource: rule["verbs"]
        for doc in docs if "roleRef" in doc and doc["subjects"][0]["name"] == account
        for rule in rules[(doc["roleRef"]["kind"], doc["roleRef"]["name"])]
        for resource in rule["resources"]
    }


def test_tunnels_are_opt_in() -> None:
    for args in ((), (*ENROLLMENT, *SCOPED)):
        rendered = _chart(*args).stdout.lower()
        assert "cloudflare" not in rendered
        assert "vasttunnel" not in rendered


def test_only_the_tunnel_process_gets_the_cloudflare_token() -> None:
    docs = [d for d in yaml.safe_load_all(_chart(*CLOUDFLARE, *SCOPED).stdout) if d]
    pods = {d["metadata"]["name"]: d["spec"]["template"]["spec"]
            for d in docs if d["kind"] == "Deployment"}
    assert [name for name, pod in pods.items() if "cf-token" in str(pod)] == [
        "op-vastai-operator-cloudflare"]
    tunnel_pod = pods["op-vastai-operator-cloudflare"]
    assert "VAST_API_KEY" not in str(tunnel_pod)
    settings = {
        next(e["value"] for e in pods[name]["containers"][0]["env"]
             if e["name"] == "VAST_CLOUDFLARE")
        for name in ("op-vastai-operator", "op-vastai-operator-cloudflare")
    }
    assert len(settings) == 1
    parsed = CloudflareSettings.from_json(settings.pop())
    assert parsed is not None and parsed.ports == {"media": 8000}


def test_tunnel_rights_are_narrow() -> None:
    docs = [d for d in yaml.safe_load_all(_chart(*CLOUDFLARE, *SCOPED).stdout) if d]
    assert _rights(docs, "op-vastai-operator-cloudflare") == {
        "customresourcedefinitions": ["list", "watch", "get"],
        "namespaces": ["list", "watch", "get"],
        "events": ["create"],
        "vasttunnels": ["get", "list", "watch", "patch"],
        "vasttunnels/status": ["patch"],
        "vastenrollments": ["get"],
        "leases": ["get", "update"],
    }
    operator = _rights(docs, "op-vastai-operator")
    assert operator["vasttunnels"] == ["create", "get", "list", "delete"]
    assert "vasttunnels/status" not in operator
    (lease,) = [r["resourceNames"] for d in docs if d["metadata"]["name"].endswith("cloudflare-lease")
                for r in d.get("rules", []) if "resourceNames" in r]
    assert lease == ["op-vastai-operator-cloudflare"]


@pytest.mark.parametrize("args, message", [
    ((*CLOUDFLARE, "--set", "rbac.secretNamespaces={sys}"), "read the Cloudflare token"),
    ((*CLOUDFLARE, *SCOPED, "--set", "enrollment.enabled=false"), "needs enrollment"),
    ((*CLOUDFLARE, *SCOPED, "--set", "cloudflare.zone="), "cloudflare.zone is required"),
])
def test_unsafe_tunnel_values_do_not_render(args: tuple[str, ...], message: str) -> None:
    result = _chart(*args)
    assert result.returncode != 0
    assert message in result.stderr


# ---------- the token broker ----------

BROKER_NAME = "op-vastai-operator-broker"
BROKER = (
    *CLOUDFLARE, *SCOPED, "--set", "cloudflare.broker.enabled=true",
    "--set", "cloudflare.broker.url=https://broker.example.com",
    "--set", "cloudflare.broker.existingSecret=broker-token",
    "--set", "cloudflare.broker.tlsSecretName=broker-tls",
    "--set", "vastApiKey.existingSecret=vast-key",
)


def _pods(*args: str) -> dict[str, dict[str, Any]]:
    return {d["metadata"]["name"]: d["spec"]["template"]["spec"]
            for d in yaml.safe_load_all(_chart(*args).stdout) if d and d["kind"] == "Deployment"}


def _secrets(pod: dict[str, Any]) -> set[str]:
    """Every Secret a pod gets, in whatever way."""
    (container,) = pod["containers"]
    assert "envFrom" not in container
    env = {e["valueFrom"]["secretKeyRef"]["name"] for e in container["env"] if "valueFrom" in e}
    return env | {v["secret"]["secretName"] for v in pod.get("volumes", []) if "secret" in v}


def test_broker_is_opt_in() -> None:
    assert "broker" not in _chart(*CLOUDFLARE, *SCOPED).stdout.lower()


def test_broker_has_neither_vast_nor_dns_credentials() -> None:
    pods = _pods(*BROKER)
    # cf-token is the one with DNS Edit. The broker has a token of its own.
    assert {name: _secrets(pod) for name, pod in pods.items()} == {
        "op-vastai-operator": {"vast-key"},
        "op-vastai-operator-cloudflare": {"cf-token"},
        "op-vastai-operator-enrollment": {"tls"},
        BROKER_NAME: {"broker-token", "broker-tls"},
    }
    pod = pods[BROKER_NAME]
    assert "VAST_API_KEY" not in str(pod)
    assert pod["serviceAccountName"] == BROKER_NAME
    assert pod["containers"][0]["command"] == ["python", "-m", "vastai_operator.cloudflare.broker"]
    (trust,) = [v["configMap"]["name"] for v in pod["volumes"] if "configMap" in v]
    assert trust == "gpu-worker-trust"


def test_broker_rights_are_narrow() -> None:
    docs = [d for d in yaml.safe_load_all(_chart(*BROKER).stdout) if d]
    assert _rights(docs, BROKER_NAME) == {
        "vastenrollments": ["get"],
        "vastconnectorlaunches": ["create", "list"],
        "vasttunnels": ["get"],
    }
    assert _granted(docs)[f"vast-enrollment/{BROKER_NAME}"] == {
        "vastenrollments": ["get"], "vastconnectorlaunches": ["create", "list"]}
    # Nobody can delete a launch, or its ID would work again.
    for account in ("op-vastai-operator", "op-vastai-operator-cloudflare", "enrollment"):
        assert "vastconnectorlaunches" not in _rights(docs, account)


def test_rentals_learn_the_url_of_the_broker() -> None:
    (container,) = _pods(*BROKER)["op-vastai-operator"]["containers"]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["VAST_CONNECTOR_URL"] == "https://broker.example.com"


@pytest.mark.parametrize("change, message", [
    ("cloudflare.enabled=false", "needs cloudflare.enabled"),
    ("cloudflare.broker.url=", "cloudflare.broker.url is required"),
    ("cloudflare.broker.existingSecret=", "cloudflare.broker.existingSecret is required"),
    ("cloudflare.broker.existingSecret=cf-token", "can change DNS"),
    ("cloudflare.broker.tlsSecretName=", "cloudflare.broker.tlsSecretName is required"),
])
def test_unsafe_broker_values_do_not_render(change: str, message: str) -> None:
    result = _chart(*BROKER, "--set", change)
    assert result.returncode != 0
    assert message in result.stderr

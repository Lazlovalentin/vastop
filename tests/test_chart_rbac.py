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

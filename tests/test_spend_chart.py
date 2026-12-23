"""The spend limit in the chart: env var of the operator and the alert."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[1]
CHART = ROOT / "deploy" / "helm" / "vastai-operator"

pytestmark = pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")


def _render(*sets: str) -> dict[str, dict[str, Any]]:
    args = [x for value in sets for x in ("--set", value)]
    out = subprocess.run(
        ["helm", "template", "vastop", str(CHART), "-n", "sys", *args],
        capture_output=True, text=True, check=True,
    ).stdout
    return {doc["kind"]: doc for doc in yaml.safe_load_all(out) if doc}


@pytest.mark.parametrize(
    ("sets", "value"),
    [
        ((), None),
        (("config.maxHourlyCostUSD=null",), None),
        (("config.maxHourlyCostUSD=12.5",), "12.5"),
        # The operator refuses to start with it; it must not mean "no limit".
        (("config.maxHourlyCostUSD=0",), "0"),
    ],
)
def test_limit_reaches_the_operator(sets: tuple[str, ...], value: str | None) -> None:
    container = _render(*sets)["Deployment"]["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env.get("VAST_MAX_HOURLY_COST_USD") == value


@pytest.mark.skipif(not shutil.which("promtool"), reason="promtool not installed")
def test_alert_fires_while_launches_are_refused(tmp_path: Path) -> None:
    groups = _render("metrics.prometheusRule.enabled=true")["PrometheusRule"]["spec"]["groups"]
    for group in groups:
        for rule in group["rules"]:
            rule.pop("annotations", None)
    (tmp_path / "rules.json").write_text(json.dumps({"groups": groups}))
    labels = {"severity": "critical", "namespace": "prod", "vastinstance": "gpu"}
    series = (
        'vastop_instance_problem{event="SpendLimitReached",namespace="prod",vastinstance="gpu"}'
    )
    (tmp_path / "test.json").write_text(json.dumps({
        "rule_files": ["rules.json"], "evaluation_interval": "1m", "tests": [{
            "interval": "1m",
            "input_series": [{"series": series, "values": "_x5 1x20 stale"}],
            "alert_rule_test": [
                {"eval_time": f"{minute}m", "alertname": "VastSpendLimitReached",
                 "exp_alerts": [{"exp_labels": labels}] if firing else []}
                for minute, firing in {4: False, 7: True, 24: True, 34: False}.items()
            ],
        }],
    }))
    proc = subprocess.run(
        ["promtool", "test", "rules", "test.json"], cwd=tmp_path, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_group_field_changes_no_existing_object() -> None:
    crd = yaml.safe_load((ROOT / "deploy" / "crds" / "vastinstancegroup-crd.yaml").read_text())
    spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
    field = spec["properties"]["maxHourlyCostUSD"]
    assert "default" not in field
    assert field["exclusiveMinimum"] is True
    assert field["minimum"] == 0

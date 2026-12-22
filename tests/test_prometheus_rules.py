"""Render the chart's alert rules and run them through promtool."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from vastai_operator.problems import PROBLEMS

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "deploy" / "helm" / "vastai-operator"

pytestmark = pytest.mark.skipif(not shutil.which("helm"), reason="helm not installed")


def _render(**values: Any) -> dict[str, dict[str, Any]]:
    args = [x for k, v in values.items() for x in ("--set-json", f"metrics.{k}={json.dumps(v)}")]
    out = subprocess.run(
        ["helm", "template", "vastop", str(CHART), "-n", "sys", *args],
        capture_output=True, text=True, check=True,
    ).stdout
    return {doc["kind"]: doc for doc in yaml.safe_load_all(out) if doc}


def _rules(**rule: Any) -> list[dict[str, Any]]:
    doc = _render(prometheusRule={"enabled": True, **rule})["PrometheusRule"]
    return doc["spec"]["groups"][0]["rules"]


def test_monitoring_objects_are_opt_in():
    assert not {"PodMonitor", "PrometheusRule"} & set(_render())


def test_labels_reach_both_objects():
    on = {"enabled": True, "labels": {"release": "prom"}}
    docs = _render(podMonitor=on, prometheusRule=on)
    for kind in ("PodMonitor", "PrometheusRule"):
        assert docs[kind]["metadata"]["labels"]["release"] == "prom"
    assert docs["PodMonitor"]["spec"]["podMetricsEndpoints"][0]["honorLabels"] is True


def test_every_problem_has_an_alert_with_a_runbook():
    rules = _rules()
    for problem in PROBLEMS:
        assert any(f'event="{problem}"' in r["expr"] for r in rules), problem
    for rule in rules:
        assert rule["labels"]["severity"] in {"critical", "warning"}
        assert {"summary", "description"} <= set(rule["annotations"])
        runbook = rule["annotations"]["runbook_url"].rsplit("/", 1)[1]
        assert (ROOT / "docs" / "runbooks" / runbook).is_file(), runbook


def test_severity_can_be_overridden():
    rules = _rules(severity={"VastInstanceStopped": "critical", "VastOperatorDown": "warning"})
    severity = {r["alert"]: r["labels"]["severity"] for r in rules}
    assert severity["VastInstanceStopped"] == "critical"
    assert severity["VastOperatorDown"] == "warning"
    assert severity["VastInstanceTerminated"] == "warning"


KEY = 'namespace="prod",vastinstance="gpu"'
LEADER = 'vastop_leader{job="sys/vastop-vastai-operator"}'


def _firing(alert: str, minutes: dict[int, bool]) -> list[dict[str, Any]]:
    labels = {"severity": "warning", "namespace": "prod", "vastinstance": "gpu"}
    return [
        {
            "eval_time": f"{minute}m",
            "alertname": alert,
            "exp_alerts": [{"exp_labels": labels}] if firing else [],
        }
        for minute, firing in minutes.items()
    ]


@pytest.mark.skipif(not shutil.which("promtool"), reason="promtool not installed")
def test_alerts_fire_and_resolve(tmp_path):
    (tmp_path / "rules.json").write_text(
        json.dumps({"groups": [{"name": "vast", "rules": [
            # promtool compares annotations literally; they are checked above.
            {k: v for k, v in rule.items() if k != "annotations"} for rule in _rules()
        ]}]})
    )
    event_at = 'vastop_instance_last_event_timestamp_seconds{event="InstanceTerminated",' + KEY + "}"
    problem = 'vastop_instance_problem{event="InstanceStopped",' + KEY + "}"
    down = {"severity": "critical", "namespace": "sys"}
    tests = [
        {   # present for 20 minutes, then gone; keep_firing_for adds 5
            "interval": "1m",
            "input_series": [{"series": problem, "values": "_x5 1x20 stale"}],
            "alert_rule_test": _firing("VastInstanceStopped", {4: False, 6: True, 24: True, 29: True, 34: False}),
        },
        {   # repaired between two scrapes: only the event time tells
            "interval": "1m",
            "input_series": [{"series": event_at, "values": "_x10 600x40"}],
            "alert_rule_test": _firing("VastInstanceTerminated", {9: False, 11: True, 14: True, 22: False}),
        },
        {   # an operator restart leaves a gap of 3 minutes
            "interval": "1m",
            "input_series": [{"series": problem, "values": "1x10 stale _x2 1x10"}],
            "alert_rule_test": _firing("VastInstanceStopped", {10: True, 12: True, 13: True, 15: True}),
        },
        {
            "interval": "1m",
            "input_series": [{"series": LEADER, "values": "1x10 0x20"}],
            "alert_rule_test": [
                {"eval_time": "10m", "alertname": "VastOperatorDown", "exp_alerts": []},
                {"eval_time": "20m", "alertname": "VastOperatorDown", "exp_alerts": [{"exp_labels": down}]},
            ],
        },
    ]
    (tmp_path / "test.json").write_text(
        json.dumps({"rule_files": ["rules.json"], "evaluation_interval": "1m", "tests": tests})
    )
    for command in (["check", "rules", "rules.json"], ["test", "rules", "test.json"]):
        proc = subprocess.run(["promtool", *command], cwd=tmp_path, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(not shutil.which("promtool"), reason="promtool not installed")
def test_certificate_alert(tmp_path):
    values = {
        "enrollment.enabled": True, "enrollment.url": "https://enroll.example.com",
        "enrollment.trustDomain": "gpu.example.com", "enrollment.tlsSecretName": "tls",
        "rbac.secretNamespaces": ["prod"], "metrics.prometheusRule.enabled": True,
    }
    args = [x for k, v in values.items() for x in ("--set-json", f"{k}={json.dumps(v)}")]
    out = subprocess.run(
        ["helm", "template", "vastop", str(CHART), "-n", "sys", *args,
         "-s", "templates/prometheusrule.yaml"],
        capture_output=True, text=True, check=True,
    ).stdout
    rules = yaml.safe_load(out)["spec"]["groups"][0]["rules"]
    (rule,) = [r for r in rules if r["alert"] == "VastWorkerCertificateExpiring"]
    runbook = rule.pop("annotations")["runbook_url"].rsplit("/", 1)[1]
    assert (ROOT / "docs" / "runbooks" / runbook).is_file()
    (tmp_path / "rules.json").write_text(
        json.dumps({"groups": [{"name": "vast", "rules": [rule]}]}))
    labels = {"severity": "critical", "namespace": "prod", "vastinstance": "gpu", "rental_id": "7"}
    # Expires after 5 h; renewed for another day at 2 h.
    series = ("vastop_worker_certificate_expiry_timestamp_seconds"
              '{namespace="prod",vastinstance="gpu",rental_id="7"}')
    test = {
        "interval": "1m",
        "input_series": [{"series": series, "values": "18000x119 104400x60"}],
        "alert_rule_test": [
            {"eval_time": f"{minute}m", "alertname": rule["alert"],
             "exp_alerts": [{"exp_labels": labels}] if firing else []}
            for minute, firing in {55: False, 70: True, 119: True, 130: False}.items()
        ],
    }
    (tmp_path / "test.json").write_text(json.dumps(
        {"rule_files": ["rules.json"], "evaluation_interval": "1m", "tests": [test]}))
    proc = subprocess.run(
        ["promtool", "test", "rules", "test.json"], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_tunnel_alerts(tmp_path):
    values = {
        "enrollment.enabled": True, "enrollment.url": "https://enroll.example.com",
        "enrollment.trustDomain": "gpu.example.com", "enrollment.tlsSecretName": "tls",
        "rbac.secretNamespaces": ["prod"], "metrics.prometheusRule.enabled": True,
        "metrics.podMonitor.enabled": True, "cloudflare": {
            "enabled": True, "accountId": "a" * 32, "zoneId": "b" * 32, "zone": "example.com",
            "existingSecret": "cf", "roles": {"media": {"port": 8000}}},
    }
    args = [x for k, v in values.items() for x in ("--set-json", f"{k}={json.dumps(v)}")]
    out = subprocess.run(
        ["helm", "template", "vastop", str(CHART), "-n", "sys", *args],
        capture_output=True, text=True, check=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    monitors = [d["metadata"]["name"] for d in docs if d["kind"] == "PodMonitor"]
    assert sorted(monitors) == ["vastop-vastai-operator", "vastop-vastai-operator-cloudflare"]
    (doc,) = [d for d in docs if d["kind"] == "PrometheusRule"]
    rules = [r for r in doc["spec"]["groups"][0]["rules"] if r["alert"].startswith("VastTunnel")]
    assert len(rules) == 4
    for rule in rules:
        runbook = rule.pop("annotations")["runbook_url"].rsplit("/", 1)[1]
        assert (ROOT / "docs" / "runbooks" / runbook).is_file()
    if not shutil.which("promtool"):
        pytest.skip("promtool not installed")

    (tmp_path / "rules.json").write_text(json.dumps({"groups": [{"name": "vast", "rules": rules}]}))
    key = {"namespace": "prod", "vasttunnel": "l1", "vastinstance": "gpu"}
    text = ",".join(f'{k}="{v}"' for k, v in key.items())
    warning, critical = {"severity": "warning"}, {"severity": "critical"}
    job = "sys/vastop-vastai-operator-cloudflare"
    cases = [
        (f'vastop_tunnel_unprovisioned_seconds{{{text},reason="DnsConflict"}}', "0+60x15 stale",
         "VastTunnelNotProvisioned", key | critical | {"reason": "DnsConflict"}, (9, 12, 20)),
        (f"vastop_tunnel_cleanup_seconds{{{text}}}", "0+60x40 stale",
         "VastTunnelCleanupIncomplete", key | warning, (29, 32, 45)),
        ('vastop_tunnel_orphans{job="x"}', "2x40 0x10",
         "VastTunnelOrphaned", {"job": "x"} | warning, (20, 35, 45)),
        (f'vastop_tunnel_leader{{job="{job}"}}', "1x10 0x20 1x10", "VastTunnelControllerDown",
         {"namespace": "sys"} | critical, (10, 25, 35)),
    ]
    tests = [{
        "interval": "1m", "input_series": [{"series": series, "values": samples}],
        "alert_rule_test": [
            {"eval_time": f"{minute}m", "alertname": alert,
             "exp_alerts": [{"exp_labels": labels}] if firing else []}
            for minute, firing in zip(minutes, (False, True, False), strict=True)
        ],
    } for series, samples, alert, labels, minutes in cases]
    (tmp_path / "test.json").write_text(json.dumps(
        {"rule_files": ["rules.json"], "evaluation_interval": "1m", "tests": tests}))
    proc = subprocess.run(
        ["promtool", "test", "rules", "test.json"], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr

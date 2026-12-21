"""O01: upgrade from 0.3.9, BlueGreen behaviour, and controller rollback (T15).

Runs the released 0.3.9 operator and the checkout's operator in a kind cluster
against the fake Vast.ai API. Needs, besides the conftest prerequisites:

    docker pull --platform linux/arm64 ghcr.io/lazlovalentin/vastop:0.3.9   # host arch
    docker save ghcr.io/lazlovalentin/vastop:0.3.9 -o v039.tar
    kind load image-archive --name vastop-test v039.tar
    git archive v0.3.9 deploy/helm/vastai-operator | tar -x -C /tmp/chart-039
    export VASTOP_OLD_CHART=/tmp/chart-039/deploy/helm/vastai-operator

Tests in this module share one operator install and run in file order.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from .harness import (
    CHART,
    HEALTH_CHECK,
    ROOT,
    Cluster,
    FakeAdmin,
    instance_cr,
    order_cr,
    template_cr,
    wait_until,
)

OLD_CHART = Path(os.environ.get("VASTOP_OLD_CHART", "/nonexistent"))
OLD_IMAGE = ("ghcr.io/lazlovalentin/vastop", "0.3.9")
NEW_IMAGE = ("vastop", "e2e")

pytestmark = pytest.mark.skipif(
    not (OLD_CHART / "Chart.yaml").exists(), reason="VASTOP_OLD_CHART not prepared"
)

SYNC = 4  # syncIntervalSeconds the harness installs


_old_installed = False


def _install(cluster: Cluster, chart: Path, image: tuple[str, str]) -> None:
    global _old_installed
    cluster.install_operator(chart, *image)
    _old_installed = chart == OLD_CHART
    # The Deployment uses Recreate; give kopf a moment to start its timers.
    time.sleep(3)


@pytest.fixture(autouse=True)
def _restore_new_operator(cluster: Cluster) -> Iterator[None]:
    """A test that fails while 0.3.9 is installed must not leave the old CRDs
    behind for the next one."""
    yield
    if _old_installed:
        _install(cluster, CHART, NEW_IMAGE)


def _running(cluster: Cluster, name: str) -> dict:
    st = cluster.status("vastinstances", name)
    return st if st.get("phase") == "Running" and st.get("instanceId") else {}


def _seed(cluster: Cluster, name: str, **instance_spec) -> dict:
    # runtype ssh: 0.3.9 sends onstart with runtype args, which Vast.ai (and
    # the fake) runs as the container entrypoint and never starts.
    cluster.apply(template_cr(f"{name}-t", runtype="ssh"), order_cr(f"{name}-o"))
    wait_until(
        lambda: cluster.status("vasttemplates", f"{name}-t").get("phase") == "Ready",
        what="template Ready",
    )
    wait_until(
        lambda: cluster.status("vastorders", f"{name}-o").get("matchCount"), what="order matches"
    )
    cluster.apply(instance_cr(name, f"{name}-t", f"{name}-o", **instance_spec))
    return wait_until(lambda: _running(cluster, name), timeout=120, what=f"{name} Running")


def _change_image(cluster: Cluster, name: str, image: str) -> None:
    cluster.patch_spec("vasttemplates", f"{name}-t", {"image": image})


# ---------------------------------------------------------------------------


def test_upgrade_from_039_keeps_rental_and_status(cluster: Cluster, fake: FakeAdmin) -> None:
    _install(cluster, OLD_CHART, OLD_IMAGE)
    before = _seed(cluster, "upg")
    creates_before = len(fake.creates())
    assert creates_before == 1

    _install(cluster, CHART, NEW_IMAGE)
    time.sleep(SYNC * 4)

    after = cluster.status("vastinstances", "upg")
    for key in ("instanceId", "offerId", "resolvedTemplate", "resolvedOrder", "lastLaunchTime"):
        assert after.get(key) == before.get(key), key
    assert after["phase"] == "Running"
    assert len(fake.creates()) == creates_before, "upgrade must not rent again"
    assert fake.destroys() == [], "upgrade must not destroy the rental"

    spec = cluster.get("vastinstances", "upg")["spec"]
    # New fields default to the old behaviour: no strategy switch on live rentals.
    # updateStrategy has no object-level default, so it stays absent = Recreate.
    assert (spec.get("updateStrategy") or {}).get("type", "Recreate") == "Recreate"
    assert spec["restartPolicy"] == "Never"


# docs/migrate-slack-to-alertmanager.md: the fields to remove from a VastAlert.
REMOVED_ALERT_FIELDS = (
    "slackWebhookSecretRef", "customTitle", "customSummaryTemplate", "clusterName",
)


def _migrate_alert(doc: dict) -> dict:
    spec = {k: v for k, v in doc["spec"].items() if k not in REMOVED_ALERT_FIELDS}
    if "actions" in spec:
        spec["actions"] = {k: v for k, v in spec["actions"].items() if k != "notify"}
    return {**doc, "spec": spec}


def test_old_and_new_examples_validate_against_new_crds(cluster: Cluster) -> None:
    docs = []
    for path in sorted((ROOT / "deploy" / "examples").glob("*.yaml")):
        docs += [(path.name, d) for d in yaml.safe_load_all(path.read_text()) if d]
    old = subprocess.run(
        ["git", "-C", str(ROOT), "ls-tree", "--name-only", "v0.3.9:deploy/examples/"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    for name in old:
        if not name.endswith(".yaml"):
            continue
        text = subprocess.run(
            ["git", "-C", str(ROOT), "show", f"v0.3.9:deploy/examples/{name}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        docs += [
            (f"v0.3.9/{name}", _migrate_alert(d) if d.get("kind") == "VastAlert" else d)
            for d in yaml.safe_load_all(text) if d
        ]

    failures = []
    for name, doc in docs:
        if doc.get("apiVersion") != "vast.ai/v1alpha1":
            continue
        doc.setdefault("metadata", {}).pop("namespace", None)
        ok, out = cluster.dry_run(doc)
        if not ok:
            failures.append(f"{name}: {out.strip()}")
    assert not failures, "\n".join(failures)


def test_blue_green_timeout_keeps_blue(cluster: Cluster, fake: FakeAdmin) -> None:
    blue = _seed(
        cluster,
        "bgt",
        healthCheck=HEALTH_CHECK,
        updateStrategy={"type": "BlueGreen", "timeoutSeconds": 60},
    )
    wait_until(
        lambda: cluster.status("vastinstances", "bgt").get("workerHealthy") is True,
        what="blue healthy",
    )
    fake.faults(new_instance_healthy=False)
    _change_image(cluster, "bgt", "registry.example/worker:v2")

    green = wait_until(
        lambda: cluster.status("vastinstances", "bgt").get("rolloverInstanceId"),
        what="green launched",
    )
    assert green != blue["instanceId"]
    st = wait_until(
        lambda: (s := cluster.status("vastinstances", "bgt")).get("blueGreenFailedTemplate") and s,
        timeout=150,
        what="green aborted",
    )
    assert st["instanceId"] == blue["instanceId"]
    assert not st.get("rolloverInstanceId")
    alive = {i["id"] for i in fake.instances()}
    assert alive == {int(blue["instanceId"])}, "only blue may survive the abort"

    # The failed template version is not retried on every sync.
    creates = len(fake.creates())
    time.sleep(SYNC * 4)
    assert len(fake.creates()) == creates


def test_blue_green_without_health_check_promotes_on_running(
    cluster: Cluster, fake: FakeAdmin
) -> None:
    blue = _seed(cluster, "bgn", updateStrategy={"type": "BlueGreen", "timeoutSeconds": 60})
    # Unhealthy worker, but no healthCheck: Running is the only gate (documented gap).
    fake.faults(new_instance_healthy=False)
    _change_image(cluster, "bgn", "registry.example/worker:v2")

    st = wait_until(
        lambda: (
            (s := cluster.status("vastinstances", "bgn")).get("instanceId")
            not in (None, blue["instanceId"])
            and s
        ),
        timeout=90,
        what="green promoted",
    )
    assert "Blue-green update complete" in st["message"]
    assert {i["id"] for i in fake.instances()} == {int(st["instanceId"])}


def _start_stuck_green(cluster: Cluster, fake: FakeAdmin, name: str) -> tuple[dict, int]:
    blue = _seed(
        cluster,
        name,
        healthCheck=HEALTH_CHECK,
        updateStrategy={"type": "BlueGreen", "timeoutSeconds": 3600},
    )
    fake.faults(new_instance_healthy=False)
    _change_image(cluster, name, "registry.example/worker:v2")
    green = wait_until(
        lambda: cluster.status("vastinstances", name).get("rolloverInstanceId"),
        what="green launched",
    )
    return blue, int(green)


def test_rollback_to_039_mid_blue_green_recreates_blue(cluster: Cluster, fake: FakeAdmin) -> None:
    """Documents the hazard: 0.3.9 knows no BlueGreen and recreates on drift."""
    _install(cluster, CHART, NEW_IMAGE)
    blue, green = _start_stuck_green(cluster, fake, "rbh")

    _install(cluster, OLD_CHART, OLD_IMAGE)
    st = wait_until(
        lambda: (
            (s := cluster.status("vastinstances", "rbh")).get("instanceId")
            not in (None, blue["instanceId"])
            and s
        ),
        what="0.3.9 recreate",
    )
    alive = {i["id"] for i in fake.instances()}
    assert int(blue["instanceId"]) not in alive, "0.3.9 destroys the serving blue"
    # The in-flight green survives as an orphaned "rollover" next to the new rental.
    assert alive == {int(st["instanceId"]), green}


def test_safe_rollback_procedure_keeps_blue(cluster: Cluster, fake: FakeAdmin) -> None:
    """Freeze drift handling, roll back, roll forward: blue serves throughout."""
    _install(cluster, CHART, NEW_IMAGE)
    blue, green = _start_stuck_green(cluster, fake, "rbs")

    cluster.patch_spec("vastinstances", "rbs", {"recreateOnTemplateUpdate": False})
    _install(cluster, OLD_CHART, OLD_IMAGE)
    time.sleep(SYNC * 4)
    st = cluster.status("vastinstances", "rbs")
    # 0.3.9 sees an expiry-style rollover whose replacement is unhealthy: it waits.
    assert st["instanceId"] == blue["instanceId"]
    assert int(st.get("rolloverInstanceId") or 0) == green
    # Observed: the API server keeps rolloverReason although the 0.3.9 schema
    # lacks it; _rollover_reason still infers it if a future schema drops it.
    assert {i["id"] for i in fake.instances()} == {int(blue["instanceId"]), green}

    _install(cluster, CHART, NEW_IMAGE)
    cluster.patch_spec(
        "vastinstances",
        "rbs",
        {
            "recreateOnTemplateUpdate": True,
            "updateStrategy": {"type": "BlueGreen", "timeoutSeconds": 60},
        },
    )
    st = wait_until(
        lambda: (s := cluster.status("vastinstances", "rbs")).get("blueGreenFailedTemplate") and s,
        timeout=150,
        what="green aborted after roll-forward",
    )
    assert st["instanceId"] == blue["instanceId"]
    assert {i["id"] for i in fake.instances()} == {int(blue["instanceId"])}
    assert len(fake.destroys()) == 1

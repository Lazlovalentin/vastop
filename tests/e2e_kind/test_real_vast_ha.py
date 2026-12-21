"""O04 on real Vast.ai: labels, adoption after a lost status, ObserveOnly. COSTS MONEY.

One cheap rental, a few minutes. Same opt-in, price cap and teardown as
test_real_vast.py. The crash is reproduced by stopping the operator and
putting the status back to what it was right after the create was sent.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from vastai_operator.labels import owner_uid

from .harness import (
    NAMESPACE,
    RELEASE,
    SYSTEM_NS,
    Cluster,
    instance_cr,
    order_cr,
    template_cr,
    wait_until,
)
from .test_real_vast import IMAGE, KEY_FILE, MAX_PRICE, real

__all__ = ["real"]

pytestmark = pytest.mark.skipif(
    os.environ.get("VASTOP_REAL_VAST") != "1" or not KEY_FILE.exists(),
    reason="real Vast.ai e2e is opt-in (VASTOP_REAL_VAST=1)",
)

DEPLOYMENT = f"deploy/{RELEASE}-vastai-operator"


def _scale(cluster: Cluster, replicas: int) -> None:
    cluster.kubectl("scale", "-n", SYSTEM_NS, DEPLOYMENT, f"--replicas={replicas}")
    if replicas:
        cluster.kubectl("rollout", "status", "-n", SYSTEM_NS, DEPLOYMENT, "--timeout=90s")
    else:
        cluster.kubectl(
            "wait", "-n", SYSTEM_NS, "--for=delete", "pod",
            "-l", f"app.kubernetes.io/instance={RELEASE}", "--timeout=90s", check=False,
        )


def _patch_status(cluster: Cluster, status: dict[str, Any]) -> None:
    cluster.kubectl(
        "patch", "vastinstances.vast.ai", "ha", "-n", NAMESPACE, "--subresource=status",
        "--type=merge", "-p", json.dumps({"status": status}),
    )


def _rows(real: dict[str, Any], uid: str) -> list[dict[str, Any]]:
    return [r for r in real["sdk"].show_instances() if owner_uid(r.get("label")) == uid]


def test_lost_status_is_adopted_and_observe_only_spares_it(
    cluster: Cluster, real: dict[str, Any]
) -> None:
    cluster.apply(
        template_cr("ha-t", image=IMAGE, diskGB=16, ports=[8080],
                    onstart="python3 /healthserver.py"),
        order_cr("ha-o", gpu={}, price={"maxPerHour": MAX_PRICE}, verifiedOnly=True,
                 refreshIntervalSeconds=600, maxResults=10),
    )
    wait_until(
        lambda: cluster.status("vasttemplates", "ha-t").get("phase") == "Ready"
        and cluster.status("vastorders", "ha-o").get("matchCount"),
        timeout=180, what="template and order",
    )
    cluster.apply(instance_cr("ha", "ha-t", "ha-o"))
    st = wait_until(
        lambda: (s := cluster.status("vastinstances", "ha")).get("instanceId") and s,
        timeout=180, what="launch",
    )
    iid = int(st["instanceId"])
    real["created"].add(iid)
    uid = (cluster.get("vastinstances", "ha") or {})["metadata"]["uid"]

    (row,) = wait_until(lambda: _rows(real, uid), timeout=60, what="labelled rental")
    assert int(row["id"]) == iid, "Vast.ai returns the label we sent"
    assert int(row["machine_id"]) == st["machineId"]

    # The process died after the create: id unknown, intent still stored.
    _scale(cluster, 0)
    rental = {k: st.get(k) for k in (
        "offerId", "hostId", "machineId", "resolvedTemplate", "resolvedTemplateHash",
        "resolvedOrder")}
    _patch_status(cluster, {
        "instanceId": None, "phase": "Resolving", "lastLaunchTime": None, "resolvedTemplate": None,
        "operation": {
            "id": row["label"].rsplit("/", 1)[1], "slot": "serving", "label": row["label"],
            "startedAt": st["lastLaunchTime"], "reason": "", "requireHealthy": False,
            "rental": rental,
        },
    })
    _scale(cluster, 1)
    st = wait_until(
        lambda: (s := cluster.status("vastinstances", "ha")).get("instanceId") and s,
        timeout=180, what="adoption",
    )
    assert int(st["instanceId"]) == iid
    assert not st.get("operation")
    assert [int(r["id"]) for r in _rows(real, uid)] == [iid], "no second rental"

    # ObserveOnly: deleting the object leaves the rental running.
    cluster.patch_spec("vastinstances", "ha", {"managementPolicy": "ObserveOnly"})
    cluster.delete("vastinstances", "ha")
    assert real["sdk"].show_instance(id=iid), "ObserveOnly must not destroy"
    # A new object watches it by id; teardown destroys it through the SDK.
    watch = instance_cr("watch", "x", "x")
    watch["spec"] = {"managementPolicy": "ObserveOnly", "externalInstanceId": iid}
    cluster.apply(watch)
    st = wait_until(
        lambda: (s := cluster.status("vastinstances", "watch")).get("message") and s
        if cluster.status("vastinstances", "watch").get("observedInstanceId") else None,
        timeout=90, what="observed",
    )
    assert st["observedInstanceId"] == iid
    assert "instanceId" not in st
    # The template cannot be deleted while a rental runs from it.
    real["sdk"].destroy_instance(id=iid)

"""CI06 on kind + fakevast: from VastTemplate references to name + version.

The start is what production has: four VastTemplates whose names carry no
version, a template without a CR, and a rental somebody made by hand. On top of
it one VastTemplate that already has a canonical name. The operator knows no
CI: the test plays CI and posts templates to Vast.ai itself.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from .harness import (
    CHART,
    HEALTH_CHECK,
    SYSTEM_NS,
    Cluster,
    FakeAdmin,
    instance_cr,
    order_cr,
    template_cr,
    wait_until,
)

REPOSITORY = "registry.example/worker"
IMAGE = f"{REPOSITORY}:v1@sha256:{'a' * 64}"
LEGACY = ("heavy-all-worker", "heavy-worker", "t2e-speed-worker", "t2e-worker")
CANONICAL = "media-5090-v0.0.1"
BLUE_GREEN = {"updateStrategy": {"type": "BlueGreen"}, "healthCheck": HEALTH_CHECK}
POLICY = {
    "creatorIds": {"default": 1},
    "roles": {"t2e-h100": {"images": [REPOSITORY]}, "media-5090": {"images": [REPOSITORY]}},
}


def _publish(fake: FakeAdmin, name: str, env: str = "-e ROLE=media") -> str:
    """What the CI job sends; returns the hash."""
    answer = fake._call("POST", "/api/v0/template/", {
        "name": name, "image": IMAGE, "env": env, "onstart": "sleep infinity", "runtype": "ssh",
        "use_ssh": True, "recommended_disk_space": 20.0, "private": True, "extra_filters": {},
        "docker_login_repo": None,
    })
    return str(answer["template"]["hash_id"])


def _template_writes(fake: FakeAdmin) -> int:
    return sum(1 for c in fake.state()["calls"]
               if c["path"] == "/api/v0/template/" and c["method"] != "GET")


def _hashes(fake: FakeAdmin) -> set[str]:
    return {t["hash_id"] for t in fake.state()["templates"]}


def _install(cluster: Cluster, mode: str) -> None:
    cluster.install_operator(
        CHART, "vastop", "e2e", config={"templateMode": mode}, release_policy=POLICY
    )


def _ready(cluster: Cluster, plural: str, name: str, phase: str) -> dict[str, Any]:
    status: dict[str, Any] = wait_until(
        lambda: (s := cluster.status(plural, name)).get("phase") == phase and s,
        what=f"{name} {phase}",
    )
    return status


def _serves(cluster: Cluster, name: str, version: str) -> int:
    status = wait_until(
        lambda: (s := cluster.status("vastinstances", name)).get("templateBinding", {})
        .get("version") == version and s.get("workerHealthy") and s,
        timeout=120, what=f"{name} on {version}",
    )
    return int(status["instanceId"])


@pytest.fixture
def production(cluster: Cluster, fake: FakeAdmin) -> Iterator[dict[str, Any]]:
    """The legacy state, then the operator switched to preserve mode."""
    _install(cluster, "manage")
    legacy = {"image": IMAGE, "env": {"ROLE": "media"}, "runtype": "ssh"}
    fake.add_offers({"id": 105, "dph_total": 0.5}, {"id": 106, "dph_total": 0.6})
    orphan = _publish(fake, "orphan", env="-e ROLE=orphan")
    manual = fake._call("PUT", "/api/v0/asks/106/", {
        "label": "by-hand", "template_hash_id": orphan, "image": IMAGE,
    })["new_contract"]
    cluster.apply(*(template_cr(n, **legacy) for n in (*LEGACY, CANONICAL)), order_cr("o"))
    for name in (*LEGACY, CANONICAL):
        _ready(cluster, "vasttemplates", name, "Ready")
    wait_until(lambda: cluster.status("vastorders", "o").get("matchCount"), what="offers")
    cluster.apply(instance_cr("old-name", "t2e-worker", "o", **BLUE_GREEN))
    _ready(cluster, "vastinstances", "old-name", "Running")
    cluster.apply(instance_cr("canonical", CANONICAL, "o", **BLUE_GREEN))
    _ready(cluster, "vastinstances", "canonical", "Running")
    before = {i["id"] for i in fake.instances()}
    hashes, writes = _hashes(fake), _template_writes(fake)
    _install(cluster, "preserve")
    try:
        yield {"manual": manual, "rentals": before, "hashes": hashes, "writes": writes}
    finally:
        for name in (*LEGACY, CANONICAL):
            _hand_over(cluster, name)


def _hand_over(cluster: Cluster, name: str) -> None:
    cluster.kubectl("annotate", "vasttemplates.vast.ai", name, "-n", "vastop-e2e",
                    "vast.ai/templates-handed-over=true", "--overwrite", check=False)


def _use(cluster: Cluster, instance: str, name: str, version: str) -> None:
    cluster.patch_spec("vastinstances", instance, {
        "templateRef": {"name": name, "version": version},
    })
    stored = cluster.get("vastinstances", instance) or {}
    assert stored["spec"]["templateRef"] == {"name": name, "version": version}


def test_migration(cluster: Cluster, fake: FakeAdmin, production: dict[str, Any]) -> None:
    rentals = production["rentals"]
    old = cluster.status("vastinstances", "old-name")["instanceId"]
    same = cluster.status("vastinstances", "canonical")["instanceId"]

    # 1. An equal template: only the reference changes.
    _use(cluster, "canonical", "media-5090", "0.0.1")
    assert _serves(cluster, "canonical", "0.0.1") == same
    assert {i["id"] for i in fake.instances()} == rentals

    # 2. CI has not published the version yet: the rental stays.
    _use(cluster, "old-name", "t2e-h100", "0.0.1")
    wait_until(
        lambda: [c["reason"] for c in
                 cluster.status("vastinstances", "old-name").get("conditions", [])]
        == ["TemplateNotFound"], what="TemplateNotFound",
    )
    assert {i["id"] for i in fake.instances()} == rentals

    # 3. Published: another hash, so one controlled blue-green replacement.
    first = _publish(fake, "t2e-h100-v0.0.1")
    second = _publish(fake, "t2e-h100-v0.0.2", env="-e ROLE=v2")
    green = _serves(cluster, "old-name", "0.0.1")
    assert green != old
    assert {i["id"] for i in fake.instances()} == (rentals - {old}) | {green}

    # 4. The next version, and back without publishing again.
    _use(cluster, "old-name", "t2e-h100", "0.0.2")
    _serves(cluster, "old-name", "0.0.2")
    _use(cluster, "old-name", "t2e-h100", "0.0.1")
    back = _serves(cluster, "old-name", "0.0.1")
    rented = {i["id"]: i["template_hash_id"] for i in fake.instances()}
    assert rented[back] == first
    assert production["manual"] in rented
    assert len(rented) == len(rentals)

    # 5. The CRs go (as with a Flux prune): not before the hand-over, and
    #    never with the templates.
    cluster.delete("vasttemplates", "t2e-worker", wait=False)
    wait_until(
        lambda: "templates-handed-over" in cluster.operator_logs(), what="the held finalizer"
    )
    assert cluster.get("vasttemplates", "t2e-worker") is not None
    for name in (*LEGACY, CANONICAL):
        _hand_over(cluster, name)
        cluster.delete("vasttemplates", name, wait=False)
    wait_until(
        lambda: not any(cluster.get("vasttemplates", n) for n in (*LEGACY, CANONICAL)),
        timeout=120, what="the CRs gone",
    )
    assert _hashes(fake) == production["hashes"] | {first, second}
    assert _template_writes(fake) == production["writes"] + 2, "only CI wrote templates"
    assert {i["id"] for i in fake.instances()} == set(rented)
    deployment = cluster.kubectl("get", "deploy", "-n", SYSTEM_NS, "-o", "json").lower()
    assert "gitlab" not in deployment


def test_group_by_version(cluster: Cluster, fake: FakeAdmin) -> None:
    """Rollout, scale-up and rollback of a group on the real API server."""
    _install(cluster, "preserve")
    fake.add_offers(*({"id": i, "dph_total": 0.5} for i in range(105, 110)))
    _publish(fake, "t2e-h100-v0.0.1")
    _publish(fake, "t2e-h100-v0.0.2", env="-e ROLE=v2")
    cluster.apply(order_cr("o"))
    cluster.apply({
        "apiVersion": "vast.ai/v1alpha1", "kind": "VastInstanceGroup",
        "metadata": {"name": "g"},
        "spec": {"replicas": 2, "templateRef": {"name": "t2e-h100", "version": "0.0.1"},
                 "orderRef": {"name": "o"}, "instanceTemplate": BLUE_GREEN},
    })

    def _on(version: str, replicas: int) -> list[int]:
        def _done() -> list[int]:
            group = cluster.status("vastinstancegroups", "g")
            children = [cluster.status("vastinstances", f"g-{i}") for i in range(replicas)]
            ok = group.get("phase") == "Ready" and group.get("updatedReplicas") == replicas and all(
                (c.get("templateBinding") or {}).get("version") == version for c in children
            )
            assert len(fake.instances()) <= replicas + 1
            return [int(c["instanceId"]) for c in children] if ok else []

        ids: list[int] = wait_until(_done, timeout=150, what=f"{replicas} replicas on {version}")
        return ids

    first = _on("0.0.1", 2)
    cluster.patch_spec("vastinstancegroups", "g", {
        "replicas": 3, "templateRef": {"name": "t2e-h100", "version": "0.0.2"},
    })
    second = _on("0.0.2", 3)
    assert not set(first) & set(second)
    assert len(fake.creates()) == 5
    cluster.patch_spec("vastinstancegroups", "g", {
        "templateRef": {"name": "t2e-h100", "version": "0.0.1"},
    })
    _on("0.0.1", 3)
    assert len(fake.creates()) == 8
    assert _template_writes(fake) == 2

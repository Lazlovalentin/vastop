"""A changed VastInstanceGroup reaches its children: one at a time, one template.

The group and instance handlers run against the real SDK over HTTP (fakevast);
``Cluster.tick`` calls them the way kopf does.
"""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import copy
import logging
from typing import Any

import kopf
import pytest

from tests.test_direct_lookup import (  # noqa: F401 -- fixtures
    IMAGE,
    POLICY,
    V1,
    V2,
    _no_template_writes,
    _policy,
    _publish,
)
from tests.test_operations import NS, World, _Patch, world  # noqa: F401
from vastai_operator import operations, releases, rollout, surge
from vastai_operator.handlers import group, instance
from vastai_operator.rollout import APPLIED, Revision

log = logging.getLogger("test")
ROLE = {"images": [IMAGE], "envOverrides": {"WORKERS": ["1", "2"]}}
STRATEGY = {"updateStrategy": {"type": "BlueGreen", "timeoutSeconds": 0}}
HEALTH = {"healthCheck": {"port": 8080}}


class Cluster:
    def __init__(self, world: World) -> None:
        self.world = world
        self.group = world.k8s.add("vastinstancegroups", "g", spec={
            "replicas": 3, "templateRef": {"name": "media-5090", "version": "0.0.1"},
            "orderRef": {"name": "ord"},
            "instanceTemplate": copy.deepcopy({**HEALTH, **STRATEGY}),
        })
        del world.k8s.objects[("vastinstances", "inst")]
        offers = world.k8s.objects[("vastorders", "ord")]["status"]["matchingOffers"]
        for i in range(4, 13):
            offers.append({"id": i, "pricePerHour": 0.1 * i, "machineId": i * 10, "hostId": i,
                           "storageCostPerGBMonth": 0.0})
            world.vast.add_offer({"id": i, "dph_total": 0.1 * i})
        self.seen: dict[str, dict[str, Any]] = {}
        self.min_serving = 99

    @property
    def spec(self) -> dict[str, Any]:
        spec: dict[str, Any] = self.group["spec"]
        return spec

    @property
    def status(self) -> dict[str, Any]:
        status: dict[str, Any] = self.group["status"]
        return status

    @property
    def children(self) -> dict[str, dict[str, Any]]:
        return {n: o for (p, n), o in self.world.k8s.objects.items() if p == "vastinstances"}

    def ids(self) -> list[int | None]:
        return [c["status"].get("instanceId") for _, c in sorted(self.children.items())]

    def versions(self) -> list[str]:
        """What the serving rentals really run."""
        names = {t["hash_id"]: t["name"] for t in self.world.vast.templates.values()}
        return [names[self.world.rentals[i]["template_hash_id"]][-5:] for i in self.ids() if i]

    async def reconcile(self) -> None:
        patch = _Patch()
        await group.reconcile(
            spec=copy.deepcopy(self.spec), patch=patch, namespace=NS, name="g",
            uid="uid-g", logger=log,
        )
        self.status.update(patch.status)

    async def _call(self, handler: Any, name: str, **extra: Any) -> bool:
        patch = _Patch()
        obj = self.children[name]
        try:
            await handler(
                spec=copy.deepcopy(obj["spec"]), status=copy.deepcopy(obj["status"]),
                patch=patch, namespace=NS, name=name, uid=obj["metadata"]["uid"], logger=log,
                **extra,
            )
        except kopf.TemporaryError:
            return False
        obj["status"].update(patch.status)
        return True

    async def tick(self, times: int = 1) -> None:
        for _ in range(times):
            await self.reconcile()
            for name in sorted(self.children):
                await self._child(name)
            for obj in self.children.values():
                obj["status"].pop("lastHealthProbeTime", None)
            serving = sum(1 for i in self.ids() if i in self.world.rentals)
            self.min_serving = min(self.min_serving, serving)

    async def _child(self, name: str) -> None:
        spec, before = copy.deepcopy(self.children[name]["spec"]), self.seen.get(name)
        done = True
        if before is None:
            done = await self._call(instance.on_create, name)
        elif before != spec:
            diff = tuple(
                kopf.DiffItem("change", ("spec", key), before.get(key), spec.get(key))
                for key in sorted(set(before) | set(spec)) if before.get(key) != spec.get(key)
            )
            done = await self._call(instance.on_update, name, diff=diff)
        if done:
            self.seen[name] = spec
        await self._call(instance.sync_status, name)
        if self.children[name]["status"].get("instanceId"):
            await self._call(instance.probe_health, name)

    async def start(self) -> list[int | None]:
        await self.tick(3)
        assert self.status["phase"] == "Ready", self.status
        self.min_serving = 99
        return self.ids()

    def restart_operator(self) -> None:
        surge.reset()
        self.seen = {n: copy.deepcopy(c["spec"]) for n, c in self.children.items()}


@pytest.fixture
def cluster(
    world: World, _no_template_writes: None, monkeypatch: pytest.MonkeyPatch
) -> Cluster:
    _policy(monkeypatch, {**POLICY, "roles": {"media-5090": ROLE}})
    surge.reset()
    monkeypatch.setattr(group, "_custom", lambda: world.k8s)
    monkeypatch.setattr(surge, "_list_siblings", lambda ns, name: list(
        world.k8s.list_namespaced_custom_object(
            group="", version="", namespace=ns, plural="vastinstances",
            label_selector=f"vast.ai/group={name}",
        )["items"]
    ))
    _publish(world)
    _publish(world, V2)
    return Cluster(world)


def _version(cluster: Cluster, version: str) -> None:
    cluster.spec["templateRef"] = {"name": "media-5090", "version": version}


# ---------- one template for all children ----------


async def test_children_get_the_binding_of_the_group(cluster: Cluster) -> None:
    await cluster.start()
    binding = cluster.status["templateBinding"]
    assert binding["fullName"] == V1
    for child in cluster.children.values():
        assert child["spec"]["templateBinding"] == binding
        assert child["status"]["templateBinding"] == binding
    assert cluster.status["updatedReplicas"] == 3


async def test_hash_changed_between_two_children(cluster: Cluster) -> None:
    cluster.spec["replicas"] = 1
    (first,) = await cluster.start()
    cluster.world.vast.templates.clear()
    _publish(cluster.world)
    cluster.spec["replicas"] = 3
    cluster.restart_operator()
    await cluster.tick(3)
    assert cluster.ids() == [first, None, None]
    assert list(cluster.world.rentals) == [first]
    reasons = [c["status"]["conditions"][0]["reason"] for _, c in sorted(cluster.children.items())]
    assert reasons[1:] == ["TemplateDrifted"] * 2
    assert cluster.status["phase"] == "Scaling"


async def test_unconfirmed_version_changes_nothing(cluster: Cluster) -> None:
    before = await cluster.start()
    _version(cluster, "0.0.9")
    cluster.spec["replicas"] = 4
    await cluster.tick(2)
    assert cluster.ids() == before
    assert all(c["spec"]["templateRef"]["version"] == "0.0.1" for c in cluster.children.values())
    assert cluster.status["phase"] in {"Scaling", "Updating"}
    assert "TemplateNotFound" in cluster.status["message"]
    cluster.spec["replicas"] = 3
    await cluster.tick()
    assert cluster.status["phase"] == "Updating"
    _version(cluster, "0.0.1")
    await cluster.tick()
    assert cluster.status["phase"] == "Ready"
    assert cluster.ids() == before


async def test_binding_is_stored_before_a_child_exists(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _crash(*args: Any) -> None:
        assert cluster.status["templateBinding"]["fullName"] == V1
        raise RuntimeError("killed")

    with monkeypatch.context() as mp:
        mp.setattr(group, "_create_child", _crash)
        with pytest.raises(RuntimeError):
            await cluster.reconcile()
    cluster.world.vast.templates.clear()
    _publish(cluster.world)
    await cluster.tick(2)
    assert cluster.world.creates() == 0, "the restarted operator keeps the first binding"


# ---------- rollout ----------


@pytest.mark.parametrize("strategy", ["BlueGreen", "Recreate"])
async def test_version_and_back(cluster: Cluster, strategy: str) -> None:
    cluster.spec["instanceTemplate"]["updateStrategy"]["type"] = strategy
    before = await cluster.start()
    _version(cluster, "0.0.2")
    updated = []
    for _ in range(12):
        await cluster.tick()
        assert len(cluster.world.rentals) <= 4
        updated.append(cluster.status["updatedReplicas"])
    assert cluster.versions() == ["0.0.2"] * 3
    assert updated == sorted(updated)
    assert {1, 2} <= set(updated), "one child after the other"
    assert cluster.status["phase"] == "Ready"
    assert cluster.min_serving >= 2
    assert not set(before) & set(cluster.ids())
    assert cluster.world.creates() == 6

    _version(cluster, "0.0.1")
    await cluster.tick(12)
    assert cluster.versions() == ["0.0.1"] * 3
    assert cluster.world.creates() == 9
    assert cluster.status["previousTemplateBinding"]["fullName"] == V2


async def test_failed_second_replacement_restart_and_rollback(cluster: Cluster) -> None:
    before = await cluster.start()
    _version(cluster, "0.0.2")
    await cluster.tick()
    assert cluster.versions() == ["0.0.2", "0.0.1", "0.0.1"]
    first = cluster.ids()[0]
    cluster.world.vast.faults.new_instance_healthy = False
    await cluster.tick(6)
    assert cluster.ids() == [first, *before[1:]]
    creates = cluster.world.creates()
    assert creates == 5, "three, the first replacement and the failed one"
    assert cluster.status["phase"] == "Updating"
    assert "stopped at g-1" in cluster.status["message"]

    cluster.restart_operator()
    await cluster.tick(4)
    assert cluster.ids() == [first, *before[1:]]
    assert cluster.world.creates() == creates, "nothing is repeated"

    cluster.world.vast.faults.new_instance_healthy = True
    _version(cluster, "0.0.1")
    await cluster.tick(6)
    assert cluster.ids()[1:] == before[1:], "the untouched replicas stay"
    assert cluster.versions() == ["0.0.1"] * 3
    assert cluster.world.creates() == creates + 1
    assert cluster.status["phase"] == "Ready"
    assert cluster.min_serving == 3


@pytest.mark.parametrize("restart_at", [1, 2, 3, 4])
async def test_restart_during_the_rollout(cluster: Cluster, restart_at: int) -> None:
    await cluster.start()
    _version(cluster, "0.0.2")
    await cluster.tick(restart_at)
    cluster.restart_operator()
    await cluster.tick(12)
    assert cluster.versions() == ["0.0.2"] * 3
    assert cluster.world.creates() == 6


async def test_scaling_together_with_a_new_version(cluster: Cluster) -> None:
    cluster.spec["replicas"] = 2
    await cluster.start()
    _version(cluster, "0.0.2")
    cluster.spec["replicas"] = 4
    await cluster.tick(12)
    assert cluster.versions() == ["0.0.2"] * 4
    assert cluster.world.creates() == 6, "new children start with the new version"
    cluster.spec["replicas"] = 2
    _version(cluster, "0.0.1")
    await cluster.tick(8)
    assert cluster.versions() == ["0.0.1"] * 2


async def test_max_surge_two(cluster: Cluster) -> None:
    cluster.spec["maxSurge"] = 2
    await cluster.start()
    _version(cluster, "0.0.2")
    await cluster.reconcile()
    changed = [c["spec"]["templateRef"]["version"] for _, c in sorted(cluster.children.items())]
    assert changed == ["0.0.2", "0.0.2", "0.0.1"]


# ---------- overrides ----------


async def test_overrides_are_added_and_removed(cluster: Cluster) -> None:
    await cluster.start()
    pins = [c["spec"]["orderRef"] for _, c in sorted(cluster.children.items())]
    cluster.spec["instanceTemplate"]["envOverrides"] = {"WORKERS": "2"}
    await cluster.tick(10)
    envs = [cluster.world.rentals[i]["_request"]["env"].get("WORKERS") for i in cluster.ids() if i]
    assert envs == ["2"] * 3
    del cluster.spec["instanceTemplate"]["envOverrides"]
    await cluster.tick(10)
    assert all("envOverrides" not in c["spec"] for c in cluster.children.values())
    envs = [cluster.world.rentals[i]["_request"]["env"].get("WORKERS") for i in cluster.ids() if i]
    assert envs == [None] * 3
    assert [c["spec"]["orderRef"] for _, c in sorted(cluster.children.items())] == pins


async def test_change_without_a_new_rental_goes_to_all_at_once(cluster: Cluster) -> None:
    before = await cluster.start()
    cluster.spec["instanceTemplate"]["restartPolicy"] = "Always"
    await cluster.reconcile()
    assert {c["spec"].get("restartPolicy") for c in cluster.children.values()} == {"Always"}
    await cluster.tick(2)
    assert cluster.ids() == before
    assert cluster.status["phase"] == "Ready"


@pytest.mark.parametrize("field", sorted(rollout.RESERVED))
async def test_nested_reference_is_refused(cluster: Cluster, field: str) -> None:
    before = await cluster.start()
    cluster.spec["instanceTemplate"][field] = {"name": "other", "version": "0.0.2"}
    _version(cluster, "0.0.2")
    await cluster.tick(2)
    assert cluster.status["phase"] == "Failed"
    assert field in cluster.status["message"]
    assert cluster.ids() == before


async def test_refused_override_reaches_no_child(cluster: Cluster) -> None:
    before = await cluster.start()
    cluster.spec["instanceTemplate"]["envOverrides"] = {"OTHER": "x"}
    await cluster.tick(2)
    assert "OTHER is not allowed" in cluster.status["message"]
    assert all("envOverrides" not in c["spec"] for c in cluster.children.values())
    assert cluster.ids() == before


# ---------- a change that reaches all children at once ----------


async def test_policy_version_recreates_one_child_at_a_time(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster.spec["instanceTemplate"]["updateStrategy"]["type"] = "Recreate"
    before = await cluster.start()
    _policy(monkeypatch, {**POLICY, "version": 2, "roles": {"media-5090": ROLE}})
    await cluster.tick()
    kept = [i for i in cluster.ids() if i in before]
    assert len(kept) == 2
    for _ in range(6):
        await cluster.tick()
    assert not set(before) & set(cluster.ids())
    assert cluster.status["phase"] == "Ready"


def test_recreate_waits_for_siblings_that_do_not_serve() -> None:
    surge.reset()
    spec = {"surge": {"group": "g", "maxSurge": 1}}
    down = [{"metadata": {"name": "g-1"}, "status": {"instanceId": 1, "phase": "Creating"}}]
    ask = {"now": lambda: 0.0, "list_siblings": lambda ns, g: down}
    assert surge.acquire(spec, NS, "g-0", **ask)[0]  # type: ignore[arg-type]
    surge.reset()
    assert not surge.acquire(spec, NS, "g-0", recreate=True, **ask)[0]  # type: ignore[arg-type]
    surge.reset()


# ---------- children without rentals to replace, and from older versions ----------


def _obj(name: str, spec: dict[str, Any], **status: Any) -> dict[str, Any]:
    return {"metadata": {"name": name}, "spec": spec, "status": status}


LEGACY = {"templateRef": {"name": "t"}, "instanceTemplate": {"envOverrides": {"A": "1"}}}


def test_child_without_a_record_loses_what_the_group_dropped() -> None:
    child = _obj("g-0", {
        "templateRef": {"name": "t"}, "orderRef": {"name": "o", "offerId": 7},
        "surge": {"group": "g"}, "apiKeySecretRef": {"name": "s"},
        "envOverrides": {"A": "1", "B": "2"}, "restartPolicy": "Always",
    }, instanceId=1, phase="Running", resolvedTemplate="t@3")
    revision = Revision.of(LEGACY)
    ((name, patch),) = revision.next_changes({"g-0": child}, 1)
    assert patch == {
        "spec": {"restartPolicy": None, "envOverrides": {"B": None}},
        "metadata": {"annotations": {APPLIED: revision.applied}},
    }
    assert name == "g-0"


def test_defaults_of_the_api_server_are_left_alone() -> None:
    revision = Revision.of({**LEGACY, "instanceTemplate": {"healthCheck": {"port": 1}, "x": None}})
    child = _obj("g-0", {
        "templateRef": {"name": "t"}, "restartPolicy": "Never",
        "healthCheck": {"port": 1, "path": "/healthz"},
    })
    child["metadata"]["annotations"] = {APPLIED: revision.applied}
    assert revision.next_changes({"g-0": child}, 1) == []


def test_legacy_template_is_rolled_out_by_name() -> None:
    children = {
        f"g-{i}": _obj(f"g-{i}", {"templateRef": {"name": "t"}},
                       instanceId=i + 1, phase="Running", resolvedTemplate="t@3")
        for i in (0, 1, 10)
    }
    same, other = Revision.of(LEGACY), Revision.of({"templateRef": {"name": "u"}})
    assert len(same.next_changes(children, 1)) == 3
    assert [name for name, _ in other.next_changes(children, 1)] == ["g-0"]
    assert other.outdated(children) == ["g-0", "g-1", "g-10"]
    assert other.describe(children) == "waiting for healthy replicas"
    children["g-0"]["spec"]["templateRef"] = {"name": "u"}
    assert other.describe(children) == "waiting for g-0"
    assert [n for n, p in other.next_changes(children, 1) if "spec" in p] == []


@pytest.mark.parametrize(
    "keep", [{"recreateOnRefChange": False}, {"managementPolicy": operations.OBSERVE_ONLY}]
)
async def test_children_that_keep_their_rental_are_not_staged(
    cluster: Cluster, keep: dict[str, Any]
) -> None:
    before = await cluster.start()
    cluster.spec["instanceTemplate"].update(keep)
    await cluster.tick()
    _version(cluster, "0.0.2")
    await cluster.tick(2)
    assert {c["spec"]["templateRef"]["version"] for c in cluster.children.values()} == {"0.0.2"}
    assert cluster.ids() == before
    assert cluster.status["phase"] == "Ready"


async def test_group_uses_its_own_key(cluster: Cluster, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Any] = []

    def _key(spec: dict[str, Any], namespace: str) -> str:
        asked.append(spec.get("apiKeySecretRef"))
        return "k"

    monkeypatch.setattr(group, "resolve_api_key", _key)
    monkeypatch.setattr(releases, "resolve_api_key", _key)
    cluster.spec["apiKeySecretRef"] = {"name": "default"}
    _policy(monkeypatch, {**POLICY, "creatorIds": {f"{NS}/default": 1},
                          "roles": {"media-5090": ROLE}})
    await cluster.reconcile()
    assert asked == [{"name": "default"}] * 2


def _versioned(name: str, version: str, **status: Any) -> dict[str, Any]:
    spec = {"templateRef": {"name": "m", "version": version}, "healthCheck": {"port": 1}}
    running = {"instanceId": 1, "phase": "Running", "workerHealthy": True,
               "launchRequest": releases.launch_request(spec)}
    return _obj(name, spec, **running | status)


def test_who_is_next() -> None:
    target = Revision.of({"templateRef": {"name": "m", "version": "0.0.2"},
                          "instanceTemplate": {"healthCheck": {"port": 1}}})

    def _next(**children: dict[str, Any]) -> list[str]:
        named = {f"g-{key[1:]}": child for key, child in children.items()}
        return [name for name, patch in target.next_changes(named, 1) if "spec" in patch]

    old, new = _versioned("", "0.0.1"), _versioned("", "0.0.2")
    down = _versioned("", "0.0.1", workerHealthy=False)
    booting = _versioned("", "0.0.2", workerHealthy=None)
    assert _next(c0=old, c1=old, c10=old) == ["g-0"]
    assert _next(c0=new, c2=old, c10=old) == ["g-2"], "in the order of the numbers"
    assert _next(c0=booting, c1=old) == [], "the updated worker has not answered yet"
    assert _next(c0=old, c1=down) == ["g-1"], "a broken replica costs nothing to replace"
    assert _next(c0=down, c1=down) == ["g-0", "g-1"]


def test_broken_child_does_not_wait_for_broken_siblings(monkeypatch: pytest.MonkeyPatch) -> None:
    surge.reset()
    down = {"instanceId": 1, "phase": "Running", "workerHealthy": False}
    monkeypatch.setattr(surge, "_list_siblings", lambda ns, g: [_obj("g-1", {}, **down)])
    spec = {"surge": {"group": "g", "maxSurge": 1}}
    ref = operations.Ref(NS, "g-0", "uid")
    patch: Any = _Patch()
    assert instance._may_recreate(spec, down, patch, ref)
    assert not instance._may_recreate(spec, down | {"workerHealthy": True}, patch, ref)
    assert "Recreate deferred" in patch.status["replacementWait"]
    surge.reset()


async def test_unconfirmed_version_is_not_ready_although_rentals_are_kept(
    cluster: Cluster,
) -> None:
    before = await cluster.start()
    cluster.spec["instanceTemplate"]["recreateOnRefChange"] = False
    _version(cluster, "0.0.9")
    await cluster.tick()
    assert cluster.status["phase"] == "Updating"
    assert "TemplateNotFound" in cluster.status["message"]
    assert cluster.ids() == before


async def test_launch_timeout_reaches_the_children_without_replacing_anything(cluster: Cluster) -> None:
    before = await cluster.start()
    creates = cluster.world.creates()
    cluster.spec["instanceTemplate"]["launchTimeoutSeconds"] = 900
    await cluster.tick(4)
    assert {c["spec"].get("launchTimeoutSeconds") for c in cluster.children.values()} == {900}
    assert cluster.ids() == before
    assert cluster.world.creates() == creates
    assert cluster.world.destroys() == []

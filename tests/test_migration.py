"""From a VastTemplate reference to name + version, without a needless rental."""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

from typing import Any

import kopf
import pytest

from tests.test_direct_lookup import (  # noqa: F401 -- fixtures
    BLUE_GREEN,
    IMAGE,
    POLICY,
    V1,
    _condition,
    _no_template_writes,
    _policy,
    _publish,
    _spec,
)
from tests.test_group_rollout import Cluster, cluster  # noqa: F401
from tests.test_operations import World, world  # noqa: F401
from vastai_operator.handlers import instance
from vastai_operator.releases import runs_template
from vastai_operator.resolver import TemplateSpec
from vastai_operator.vast_client import InstanceState

ORDER = {"orderRef": {"name": "ord"}}


async def _legacy(world: World, row: dict[str, Any], **spec: Any) -> int:
    """A rental launched through a VastTemplate that points at ``row``."""
    world.k8s.add(
        "vasttemplates", "old",
        spec={"image": row["image"], "diskGB": 32, "runtype": row["runtype"],
              "env": {"ROLE": "media"}, "onstart": "/app/start.sh"},
        status={"phase": "Ready", "vastTemplateHash": row["hash_id"], "syncedGeneration": 1},
    )
    world.obj["spec"] = {"templateRef": {"name": "old"}, **ORDER, **spec}
    iid = await world.launch()
    assert world.status.get("launchRevision") is None
    del world.k8s.objects[("vasttemplates", "old")]
    return iid


async def _migrate(world: World, by_update: bool, **spec: Any) -> None:
    before, world.obj["spec"] = world.obj["spec"], _spec(**spec)
    if by_update:
        diff = (
            kopf.DiffItem("change", ("spec", "templateRef", "name"),
                          before["templateRef"]["name"], "media-5090"),
            kopf.DiffItem("add", ("spec", "templateRef", "version"), None, "0.0.1"),
        )
        await world.run(instance.on_update, diff=diff)
    for _ in range(3):
        await world.run(instance.sync_status)


@pytest.mark.parametrize("strategy", [{}, BLUE_GREEN], ids=["Recreate", "BlueGreen"])
@pytest.mark.parametrize("runtype", ["ssh", "args"])
@pytest.mark.parametrize("by_update", [True, False], ids=["update", "sync"])
async def test_equal_template_keeps_the_rental(
    world: World, runtype: str, by_update: bool, strategy: dict[str, Any]
) -> None:
    row = _publish(world, runtype=runtype)
    iid = await _legacy(world, row, **strategy)
    await _migrate(world, by_update, **strategy)
    assert list(world.rentals) == [iid]
    assert world.creates() == 1
    assert _condition(world) == ("True", "TemplateResolved")
    assert world.status["templateBinding"]["fullName"] == V1
    assert world.status["resolvedTemplate"] == "media-5090@v0.0.1"
    assert world.status["launchRevision"].startswith("sha256:")

    # From here on it behaves like any versioned rental.
    row["env"] = "-e ROLE=other"
    world.obj["spec"]["restartPolicy"] = "Always"
    world.status.update(workerHealthy=False, lastLaunchTime="2026-01-01T00:00:00+00:00")
    await world.run(instance.sync_status)
    assert _condition(world) == ("False", "TemplateDrifted")
    assert list(world.rentals) == [iid]


async def test_account_env_of_the_rental_is_ignored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _policy(monkeypatch, {**POLICY, "accountEnv": ["HF_TOKEN"]})
    iid = await _legacy(world, _publish(world))
    world.rentals[iid]["extra_env"] += [["HF_TOKEN", "x"], ["-p 8080:8080", "1"]]
    await _migrate(world, True)
    assert list(world.rentals) == [iid]


@pytest.mark.parametrize(
    "change",
    [{"extra_env": [["ROLE", "other"]]}, {"extra_env": [["ROLE", "media"], ["X", "1"]]},
     {"extra_env": []},
     {"onstart": "/app/other.sh"}, {"image_uuid": f"{IMAGE}:v8.3.0"},
     {"template_hash_id": "other"}],
)
async def test_different_rental_is_replaced_once(world: World, change: dict[str, Any]) -> None:
    iid = await _legacy(world, _publish(world))
    world.rentals[iid].update(change)
    await _migrate(world, True)
    assert iid not in world.rentals
    assert len(world.rentals) == 1
    assert world.creates() == 2


def test_a_rental_with_unknown_env_is_not_taken_for_equal() -> None:
    template = TemplateSpec(
        name="m", generation=0, image="i", disk_gb=1, env={}, onstart="run", ssh_key=None,
        template_hash_id="h",
    )
    row = {"id": 1, "template_hash_id": "h", "image_uuid": "i", "onstart": "run"}
    assert runs_template(InstanceState.from_api({**row, "extra_env": {}}), template)
    assert not runs_template(InstanceState.from_api(row), template)


async def test_non_canonical_name_is_replaced_blue_green(world: World) -> None:
    """The four templates in production: their names have no version."""
    old = _publish(world, "t2e-worker")
    iid = await _legacy(world, old, **BLUE_GREEN)
    new = _publish(world)
    world.vast.faults.boot_seconds = 60
    await _migrate(world, True, **BLUE_GREEN)
    assert iid in world.rentals, "the old rental serves until the new one is ready"
    world.vast.faults.boot_seconds = 0
    for row in world.rentals.values():
        row["start_date"] -= 120
    await world.run(instance.sync_status)
    (serving,) = world.rentals.values()
    assert serving["template_hash_id"] == new["hash_id"]
    assert len(world.vast.templates) == 2


async def test_group_moves_to_versions_without_a_rental(cluster: Cluster) -> None:
    (row,) = [t for t in cluster.world.vast.templates.values() if t["name"] == V1]
    cluster.world.k8s.add(
        "vasttemplates", "old",
        spec={"image": row["image"], "diskGB": 32, "runtype": "ssh",
              "env": {"ROLE": "media"}, "onstart": "/app/start.sh"},
        status={"phase": "Ready", "vastTemplateHash": row["hash_id"], "syncedGeneration": 1},
    )
    cluster.spec["templateRef"] = {"name": "old"}
    before = await cluster.start()
    cluster.spec["templateRef"] = {"name": "media-5090", "version": "0.0.1"}
    await cluster.tick(6)
    assert cluster.ids() == before
    assert cluster.status["phase"] == "Ready"
    assert cluster.status["updatedReplicas"] == 3
    del cluster.world.k8s.objects[("vasttemplates", "old")]
    await cluster.tick(2)
    assert cluster.ids() == before


def test_env_is_not_in_the_repr() -> None:
    state = InstanceState.from_api({"id": 1, "extra_env": {"A": "s3cret"}})
    assert state.env == {"A": "s3cret"}
    assert "s3cret" not in repr(state)
    assert InstanceState.from_api({"id": 1, "extra_env": [["A", "x"]]}).env is None

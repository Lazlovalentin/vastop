"""Interrupted launches, ownership and ObserveOnly, against the real SDK.

The Vast.ai side is tests/fakevast over HTTP, Kubernetes is the in-memory
FakeK8s. A "crash" is a create whose result never reaches the status: the
handler's patch is thrown away, as when the process dies.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import random
from collections.abc import Iterator
from typing import Any

import kopf
import pytest
from kubernetes.client import ApiException

from tests.fake_k8s import FakeK8s
from tests.fakevast.server import FakeVast, serve
from tests.test_wire_fakevast import _sdk_with_url
from vastai_operator import (
    failed_machines,
    labels,
    leadership,
    operations,
    resolver,
    surge,
    vast_client,
)
from vastai_operator.handlers import alert, group, instance
from vastai_operator.health import HealthCheckConfig
from vastai_operator.leadership import NotLeaderError
from vastai_operator.operations import (
    REPLACEMENT,
    SERVING,
    Journal,
    LaunchRefused,
    OperationBlocked,
    OperationPending,
    Ref,
)
from vastai_operator.vast_client import InstanceState, NotOwnedError, VastClient

NS = "default"
REF = Ref(NS, "inst", "uid-inst")
SPEC: dict[str, Any] = {"templateRef": {"name": "tmpl"}, "orderRef": {"name": "ord"}}
BLUE_GREEN = {**SPEC, "updateStrategy": {"type": "BlueGreen", "requireHealthy": False}}
logger = logging.getLogger("test")


class _Patch:
    def __init__(self) -> None:
        self.status: dict[str, Any] = {}


async def _lost(ref: Ref, patch: Any) -> None:
    """The process died before the status write."""


class World:
    def __init__(self, vast: FakeVast, k8s: FakeK8s) -> None:
        self.vast = vast
        self.k8s = k8s
        k8s.add(
            "vasttemplates", "tmpl",
            spec={"image": "w:v1", "diskGB": 10, "runtype": "ssh"},
            status={"phase": "Ready", "vastTemplateHash": "hash-1", "syncedGeneration": 1},
        )
        k8s.add(
            "vastorders", "ord",
            status={"matchingOffers": [
                {"id": i, "pricePerHour": 0.1 * i, "machineId": i * 10, "hostId": i * 100,
                 "storageCostPerGBMonth": 0.0}
                for i in (1, 2, 3)
            ], "cheapestOfferId": 1},
        )
        k8s.add("vastinstances", "inst", spec=dict(SPEC))
        for i in (1, 2, 3):
            vast.add_offer({"id": i, "dph_total": 0.1 * i})

    @property
    def obj(self) -> dict[str, Any]:
        return self.k8s.objects[("vastinstances", "inst")]

    @property
    def status(self) -> dict[str, Any]:
        return self.obj["status"]

    @property
    def rentals(self) -> dict[int, dict[str, Any]]:
        return self.vast.instances

    def creates(self) -> int:
        return sum(1 for c in self.vast.calls if c["path"].startswith("/api/v0/asks/"))

    def destroys(self) -> list[int]:
        return [int(c["path"].split("/")[4]) for c in self.vast.calls if c["method"] == "DELETE"]

    def manual_rental(self, label: str | None, offer: int = 99) -> int:
        self.vast.add_offer({"id": offer, "dph_total": 9.0})
        _, body = self.vast.create_instance(offer, {"label": label})
        return int(body["new_contract"])

    async def run(self, handler: Any, *, crash: bool = False, **extra: Any) -> _Patch:
        """Call a handler like kopf does; ``crash`` loses what it wanted to store."""
        patch = _Patch()
        with pytest.MonkeyPatch.context() as mp:
            if crash:
                mp.setattr(operations, "_flush", _lost)
            await handler(
                patch=patch, namespace=NS, name="inst", uid=self.obj["metadata"]["uid"],
                logger=logger, **extra,
            )
        assert crash or not patch.status, "a handler stores its result before it returns"
        return patch

    async def launch(self) -> int:
        await self.run(instance.on_create)
        return int(self.status["instanceId"])

    def edit_template(self) -> None:
        tmpl = self.k8s.objects[("vasttemplates", "tmpl")]
        tmpl["metadata"]["generation"] = 2
        tmpl["status"].update(vastTemplateHash="hash-2", syncedGeneration=2)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    vast, k8s = FakeVast(), FakeK8s()
    vast.faults.boot_seconds = 0
    server = serve(vast, "127.0.0.1", 0)
    monkeypatch.setattr(vast_client, "VastAI", _sdk_with_url(server.server_address[1]))
    monkeypatch.setattr(vast_client, "_inventory", {})
    monkeypatch.setenv("VAST_API_KEY", "k")
    for module in (operations, resolver, alert, failed_machines):
        monkeypatch.setattr(module, "_custom", lambda: k8s)
    # No shared inventory cache: every tick sees the account as it is.
    monkeypatch.setattr(
        operations, "CONFIG", dataclasses.replace(operations.CONFIG, sync_interval_seconds=0)
    )
    yield World(vast, k8s)
    server.shutdown()
    vast.reset()


def _settle_window(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(
        operations, "CONFIG",
        dataclasses.replace(
            operations.CONFIG, sync_interval_seconds=0, create_settle_seconds=seconds
        ),
    )


def _short_sdk_timeout(monkeypatch: pytest.MonkeyPatch, world: World, seconds: float) -> None:
    factory = vast_client.VastAI

    def _make(**kwargs: Any) -> Any:
        sdk = factory(**kwargs)
        sdk.client.timeout = seconds
        return sdk

    monkeypatch.setattr(vast_client, "VastAI", _make)


# ---------- labels ----------


def test_label_round_trip() -> None:
    label = labels.rental_label("x" * 100, "uid-1", "op1")
    assert labels.owner_uid(label) == "uid-1"
    assert len(label) < 100


@pytest.mark.parametrize(
    "label",
    [None, "", "inst", "vastop", "vastop/inst", "vastop/inst/uid-1", "vastop/inst//op",
     "vastop/inst/uid-1/", "vastop/inst/uid-1/op/extra", "my-vastop/inst/uid-1/op", 7],
)
def test_foreign_labels_have_no_owner(label: object) -> None:
    assert labels.owner_uid(label) is None


# ---------- intent before create ----------


async def test_intent_is_stored_before_the_create_and_removed_with_the_result(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored_at_create: list[Any] = []
    real = world.vast.create_instance

    def _spy(offer_id: int, body: dict[str, Any]) -> Any:
        stored_at_create.append((world.status.get("operation") or {}).get("label"))
        assert body["label"] == stored_at_create[-1]
        return real(offer_id, body)

    monkeypatch.setattr(world.vast, "create_instance", _spy)
    iid = await world.launch()
    assert stored_at_create[0] is not None
    assert "operation" not in world.status
    assert labels.owner_uid(world.rentals[iid]["label"]) == "uid-inst"


async def test_no_secrets_in_the_intent(world: World) -> None:
    world.k8s.objects[("vasttemplates", "tmpl")]["spec"]["env"] = {"TOKEN": "s3cret"}
    world.obj["spec"]["envOverrides"] = {"OTHER": "s3cret"}
    await world.launch()
    assert "s3cret" not in repr(world.k8s.status_patches)


async def test_refused_offer_gets_a_new_operation(world: World) -> None:
    world.vast.offers[1]["rented"] = True
    iid = await world.launch()
    assert world.rentals[iid]["ask_id"] == 2
    asked = [c["body"]["label"] for c in world.vast.calls if "/asks/" in c["path"]]
    assert len(set(asked)) == 2


# ---------- T01: create without a recorded result ----------


async def test_crash_after_create_adopts_the_rental(world: World) -> None:
    await world.run(instance.on_create, crash=True)
    assert "instanceId" not in world.status
    iid = await world.launch()
    assert list(world.rentals) == [iid]
    assert world.creates() == 1
    assert world.status["offerId"] == 1
    assert world.status["machineId"] == 10
    assert world.status["resolvedTemplate"] == "tmpl@1"
    assert "operation" not in world.status


async def test_timeout_after_successful_create_adopts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_sdk_timeout(monkeypatch, world, 0.3)
    world.vast.faults.create_delay_seconds = 1.0
    world.vast.faults.create_delay_count = 1
    with pytest.raises(kopf.TemporaryError, match="create failed"):
        await world.run(instance.on_create)
    await world.launch()
    assert len(world.rentals) == 1
    assert world.creates() == 1


async def test_unknown_outcome_waits_then_launches_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.vast.faults.create_status = [503]
    with pytest.raises(kopf.TemporaryError, match="503"):
        await world.run(instance.on_create)
    with pytest.raises(OperationPending, match="no known outcome"):
        await world.run(instance.on_create)
    assert world.creates() == 1, "never repeated while a late create may still appear"
    _settle_window(monkeypatch, 0)
    await world.launch()
    assert len(world.rentals) == 1


async def test_repeated_reconcile_keeps_one_rental(world: World) -> None:
    await world.launch()
    for _ in range(4):
        await world.run(instance.sync_status)
    await world.run(instance.on_create)
    assert world.creates() == 1


async def test_concurrent_launches_rent_once(world: World) -> None:
    await asyncio.gather(world.run(instance.on_create), world.run(instance.on_create))
    assert world.creates() == 1


async def test_two_processes_cannot_both_record_an_intent(world: World) -> None:
    """Without the in-process lock the compare-and-swap still decides."""
    first, second = Journal(REF, SERVING, {}), Journal(REF, SERVING, {})
    await first._check_live()
    await second._check_live()
    await first.begin({"offerId": 1})
    with pytest.raises(OperationPending):
        await second.begin({"offerId": 2})
    assert world.status["operation"]["rental"] == {"offerId": 1}


async def test_stale_handler_does_not_launch_over_a_newer_rental(world: World) -> None:
    await world.launch()
    stale = Journal(REF, SERVING, {"instanceId": None})
    with pytest.raises(LaunchRefused, match="instanceId is already"):
        await stale._check_live()


async def test_launch_refused_for_a_recreated_object(world: World) -> None:
    world.obj["metadata"]["uid"] = "uid-new"
    with pytest.raises(LaunchRefused, match="recreated"):
        await operations.read_live(REF)


async def test_launch_refused_while_deleting(world: World) -> None:
    world.obj["metadata"]["deletionTimestamp"] = "2026-12-22T00:00:00Z"
    with pytest.raises(LaunchRefused, match="deleted"):
        await world.run(instance.on_create)
    assert world.creates() == 0


async def test_write_conflicts_are_rechecked_and_bounded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = operations._write_status

    async def _conflict(ref: Ref, fields: dict[str, Any], version: str | None) -> str | None:
        return None if version else await real(ref, fields, version)

    monkeypatch.setattr(operations, "_write_status", _conflict)
    with pytest.raises(LaunchRefused, match="keeps changing"):
        await world.run(instance.on_create)
    assert world.creates() == 0


# ---------- recreate paths ----------


async def test_crash_during_recreate_adopts_the_new_rental(world: World) -> None:
    first = await world.launch()
    world.edit_template()
    await world.run(instance.sync_status, crash=True)
    assert first not in world.rentals
    await world.run(instance.sync_status)
    (new,) = world.rentals
    assert world.status["instanceId"] == new
    assert world.status["resolvedTemplate"] == "tmpl@2"
    await world.run(instance.sync_status)
    assert list(world.rentals) == [new]


async def test_crash_after_ref_change_does_not_replace_twice(world: World) -> None:
    await world.launch()
    world.k8s.objects[("vasttemplates", "tmpl-b")] = {
        "metadata": {"name": "tmpl-b", "generation": 1, "uid": "t", "resourceVersion": "1"},
        "spec": {"image": "w:v2", "diskGB": 10}, "status": {
            "phase": "Ready", "vastTemplateHash": "hash-b", "syncedGeneration": 1},
    }
    world.obj["spec"]["templateRef"] = {"name": "tmpl-b"}
    diff = [kopf.DiffItem(kopf.DiffOperation.CHANGE, ("spec", "templateRef", "name"), "tmpl", "tmpl-b")]
    await world.run(instance.on_update, diff=diff, crash=True)
    creates = world.creates()
    with pytest.raises(kopf.TemporaryError, match="adopted"):
        await world.run(instance.on_update, diff=diff)
    await world.run(instance.on_update, diff=diff)
    assert world.creates() == creates
    assert list(world.rentals) == [world.status["instanceId"]]
    assert world.status["resolvedTemplate"] == "tmpl-b@1"


async def test_crash_after_green_launch_finds_the_green(world: World) -> None:
    """T14: blue stays, the same green is adopted and promoted."""
    world.obj["spec"] = dict(BLUE_GREEN)
    blue = await world.launch()
    world.edit_template()
    await world.run(instance.sync_status, crash=True)
    (green,) = set(world.rentals) - {blue}

    await world.run(instance.sync_status)
    assert world.status["instanceId"] == blue
    assert world.status["rolloverInstanceId"] == green
    assert world.status["rolloverReason"] == "BlueGreen"
    assert world.creates() == 2

    await world.run(instance.sync_status)
    assert world.status["instanceId"] == green
    assert list(world.rentals) == [green]


async def test_failed_destroy_of_a_green_keeps_its_record(world: World) -> None:
    world.obj["spec"] = dict(BLUE_GREEN)
    blue = await world.launch()
    world.edit_template()
    await world.run(instance.sync_status)
    green = world.status["rolloverInstanceId"]
    world.vast.patch_instance(green, {"actual_status": "created", "intended_status": "stopped"})
    world.vast.faults.destroy_status = [500]
    with pytest.raises(kopf.TemporaryError, match="Destroy of instance"):
        await world.run(instance.sync_status)
    assert world.status["rolloverInstanceId"] == green
    await world.run(instance.sync_status)
    assert list(world.rentals) == [blue]


def test_pending_replacement_occupies_the_surge_slot() -> None:
    surge.reset()
    spec = {"surge": {"group": "g", "maxSurge": 1, "spreadBy": ["hostId"]}}
    sibling = {"metadata": {"name": "g-0"}, "status": {"operation": {
        "slot": REPLACEMENT, "rental": {"offerId": 5, "hostId": 500, "machineId": 50}}}}
    granted, _ = surge.acquire(spec, NS, "g-1", list_siblings=lambda *_: [sibling])
    assert not granted
    offers, hosts = surge.sibling_occupancy(spec, NS, "g-1", lambda *_: [sibling])
    assert offers == {5}
    assert hosts == {("hostId", 500)}


def test_group_does_not_repin_a_child_with_an_unsettled_launch() -> None:
    child = {"spec": {"orderRef": {"offerId": 1}}, "status": {"operation": {"slot": SERVING}}}
    assert not group._needs_offer(child, {2, 3})
    assert group._needs_offer({**child, "status": {}}, {2, 3})


# ---------- several candidates ----------


async def test_two_rentals_with_the_operation_label_block(world: World) -> None:
    await world.run(instance.on_create, crash=True)
    world.manual_rental(world.status["operation"]["label"])
    with pytest.raises(OperationBlocked, match="surplus"):
        await world.run(instance.on_create)
    assert world.creates() == 1
    assert world.destroys() == []


async def test_label_on_another_machine_is_not_adopted(world: World) -> None:
    world.vast.faults.create_status = [503]
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    world.manual_rental(world.status["operation"]["label"])
    with pytest.raises(OperationBlocked):
        await world.run(instance.on_create)
    assert "instanceId" not in world.status


async def test_late_create_blocks_new_rentals_but_keeps_the_serving_one(world: World) -> None:
    serving = await world.launch()
    late = world.manual_rental(labels.rental_label("inst", "uid-inst", "lateop"))
    world.edit_template()  # would normally destroy and relaunch

    await world.run(instance.sync_status)
    assert world.status["unrecordedRentals"] == [late]
    assert "operationBlocked" not in world.status, "one sighting is not an alert yet"
    await world.run(instance.sync_status)
    assert str(late) in world.status["operationBlocked"]
    assert world.status["phase"] == "Running", "state is still mirrored"
    assert set(world.rentals) == {serving, late}
    assert world.creates() == 1

    world.vast.destroy(late)
    await world.run(instance.sync_status)
    assert "operationBlocked" not in world.status
    assert "unrecordedRentals" not in world.status
    assert world.status["resolvedTemplate"] == "tmpl@2", "work resumes by itself"


async def test_no_inventory_means_no_launch_but_state_is_mirrored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = await world.launch()
    world.edit_template()

    async def _down(self: VastClient, max_age: float = 0.0) -> list[dict[str, Any]]:
        raise vast_client.VastAPIError("show_instances failed: 502")

    monkeypatch.setattr(VastClient, "list_instances", _down)
    await world.run(instance.sync_status)
    assert world.status["phase"] == "Running"
    assert list(world.rentals) == [serving]


async def test_blocked_instance_still_promotes_a_running_green(world: World) -> None:
    world.obj["spec"] = dict(BLUE_GREEN)
    blue = await world.launch()
    world.edit_template()
    await world.run(instance.sync_status)
    green = world.status["rolloverInstanceId"]
    world.manual_rental(labels.rental_label("inst", "uid-inst", "lateop"))
    world.vast.destroy(blue)
    await world.run(instance.sync_status)
    assert world.status["instanceId"] == green


async def test_ref_change_is_held_while_blocked(world: World) -> None:
    serving = await world.launch()
    world.status["operationBlocked"] = "look at 7"
    diff = [kopf.DiffItem(kopf.DiffOperation.CHANGE, ("spec", "orderRef", "name"), "a", "ord")]
    with pytest.raises(kopf.TemporaryError, match="look at 7"):
        await world.run(instance.on_update, diff=diff)
    assert list(world.rentals) == [serving]


def test_blocked_operation_fires_one_alert() -> None:
    enabled = {"OperationBlocked"}
    current = {"status": {"phase": "Running", "instanceId": 1, "operationBlocked": "x"}}
    assert alert._classify_event(enabled, {}, current) == "OperationBlocked"
    seen = {"lastObservedOperationBlocked": True, "lastObservedInstanceId": 1}
    assert alert._classify_event(enabled, seen, current) is None
    assert "OperationBlocked" in alert.NEVER_RECREATE


@pytest.mark.parametrize("extra", [{"operation": {"id": "x"}}, {"operationBlocked": "x"}])
async def test_alert_does_not_recreate_an_unsettled_instance(
    world: World, extra: dict[str, Any]
) -> None:
    iid = await world.launch()
    world.status.update(extra)
    assert await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=world.obj, logger=logger
    ) is None
    assert list(world.rentals) == [iid]


async def test_alert_recreate_stops_when_the_destroy_fails(world: World) -> None:
    iid = await world.launch()
    world.vast.faults.destroy_status = [500]
    with pytest.raises(kopf.TemporaryError, match="Destroy before recreate"):
        await alert._do_recreate(
            namespace=NS, instance_name="inst", instance_obj=world.obj, logger=logger
        )
    assert list(world.rentals) == [iid]


# ---------- T20: only own rentals are destroyed ----------


async def test_delete_leaves_similar_rentals_alone(world: World) -> None:
    own = await world.launch()
    foreign = {
        world.manual_rental("inst", 91),
        world.manual_rental("vastop/inst", 92),
        world.manual_rental(labels.rental_label("inst", "uid-of-someone-else", "op"), 93),
        world.manual_rental(None, 94),
    }
    await world.run(instance.on_delete)
    assert set(world.rentals) == foreign
    assert world.destroys() == [own]


async def test_delete_cleans_a_launch_that_was_cut_off(world: World) -> None:
    await world.run(instance.on_create, crash=True)
    await world.run(instance.on_delete)
    assert world.rentals == {}


async def test_delete_waits_for_a_create_with_unknown_outcome(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.vast.faults.create_status = [503]
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    with pytest.raises(OperationPending):
        await world.run(instance.on_delete)
    _settle_window(monkeypatch, 0)
    await world.run(instance.on_delete)


async def test_delete_destroys_both_rentals_of_a_blue_green(world: World) -> None:
    world.obj["spec"] = dict(BLUE_GREEN)
    await world.launch()
    world.edit_template()
    await world.run(instance.sync_status)
    assert len(world.rentals) == 2
    await world.run(instance.on_delete)
    assert world.rentals == {}


async def test_repeated_delete_is_harmless(world: World) -> None:
    """The finalizer survives a crash after the destroy; the retry finds nothing."""
    await world.launch()
    await world.run(instance.on_delete)
    await world.run(instance.on_delete)
    assert world.rentals == {}


async def test_delete_keeps_the_finalizer_when_the_destroy_fails(world: World) -> None:
    iid = await world.launch()
    world.vast.faults.destroy_status = [500]
    with pytest.raises(vast_client.VastAPIError):
        await world.run(instance.on_delete)
    assert list(world.rentals) == [iid]


async def test_delete_reports_rentals_it_cannot_attribute(world: World) -> None:
    await world.launch()
    late = world.manual_rental(labels.rental_label("inst", "uid-inst", "lateop"))
    with pytest.raises(kopf.TemporaryError, match=str(late)):
        await world.run(instance.on_delete)
    assert list(world.rentals) == [late]


async def test_delete_of_a_never_launched_instance_needs_no_api_key(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VAST_API_KEY")
    await world.run(instance.on_delete)


async def test_client_refuses_a_rental_of_another_instance(world: World) -> None:
    iid = world.manual_rental(labels.rental_label("other", "uid-other", "op"))
    other_owner, no_owner = VastClient("k", owner_uid="uid-inst"), VastClient("k")
    with pytest.raises(NotOwnedError):
        await other_owner.destroy_instance(iid)
    with pytest.raises(NotOwnedError):
        await no_owner.destroy_instance(iid)
    assert iid in world.rentals


async def test_rental_from_before_labels_can_be_destroyed(world: World) -> None:
    iid = world.manual_rental(None)
    await VastClient("k", owner_uid="uid-inst").destroy_instance(iid)
    assert world.rentals == {}


# ---------- ObserveOnly ----------


async def test_observing_an_external_rental_never_touches_it(world: World) -> None:
    iid = world.manual_rental("hand made")
    world.obj["spec"] = {"managementPolicy": "ObserveOnly", "externalInstanceId": iid}
    await world.run(instance.on_create)
    await world.run(instance.sync_status)
    assert world.status["phase"] == "Running"
    assert world.status["observedInstanceId"] == iid
    assert "instanceId" not in world.status
    await world.run(instance.on_update, diff=[])
    await world.run(instance.on_delete)
    assert iid in world.rentals
    assert world.creates() == 0


async def test_observed_rental_that_disappears_is_reported(world: World) -> None:
    world.obj["spec"] = {"managementPolicy": "ObserveOnly", "externalInstanceId": 4040}
    await world.run(instance.sync_status)
    assert world.status["phase"] == "Failed"
    assert "not found" in world.status["message"]


async def test_observe_only_pauses_a_managed_rental(world: World) -> None:
    iid = await world.launch()
    world.obj["spec"].update(managementPolicy="ObserveOnly", restartPolicy="Always")
    world.edit_template()
    await world.run(instance.sync_status)
    assert await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=world.obj, logger=logger
    ) is None
    await world.run(instance.on_delete)
    assert list(world.rentals) == [iid]

    del world.obj["spec"]["managementPolicy"]
    await world.run(instance.sync_status)
    assert world.status["resolvedTemplate"] == "tmpl@2"


async def test_lifting_observe_only_does_not_adopt_the_external_rental(world: World) -> None:
    external = world.manual_rental("hand made")
    world.obj["spec"] = {"managementPolicy": "ObserveOnly", "externalInstanceId": external}
    await world.run(instance.sync_status)
    world.obj["spec"] = dict(SPEC)
    diff = [kopf.DiffItem(
        kopf.DiffOperation.CHANGE, ("spec", "managementPolicy"), "ObserveOnly", None)]
    await world.run(instance.on_update, diff=diff)
    await world.run(instance.sync_status)
    assert world.status["instanceId"] != external
    assert "observedInstanceId" not in world.status
    await world.run(instance.on_delete)
    assert list(world.rentals) == [external]


async def test_policy_set_during_a_launch_is_honoured(world: World) -> None:
    """The handler decided on an old spec; the live object is checked again."""
    journal = Journal(REF, SERVING, {})
    world.obj["spec"]["managementPolicy"] = "ObserveOnly"
    with pytest.raises(LaunchRefused, match="ObserveOnly"):
        await journal._check_live()


# ---------- handlers of one object overlapping ----------


def _change_template_ref(world: World) -> list[kopf.DiffItem]:
    world.k8s.add(
        "vasttemplates", "tmpl2", spec={"image": "w:v2", "diskGB": 10, "runtype": "ssh"},
        status={"phase": "Ready", "vastTemplateHash": "hash-9", "syncedGeneration": 1},
    )
    world.obj["spec"]["templateRef"] = {"name": "tmpl2"}
    return [kopf.DiffItem(
        kopf.DiffOperation.CHANGE, ("spec", "templateRef", "name"), "tmpl", "tmpl2")]


def _only_the_recorded_rental(world: World) -> None:
    assert list(world.rentals) == [world.status["instanceId"]]
    assert "operationBlocked" not in world.status


@pytest.mark.parametrize("seed", range(12))
async def test_overlapping_handlers_end_with_one_rental(
    world: World, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """on_update, the sync timer and an alert recreate at once, random latency."""
    rng = random.Random(seed)
    await world.launch()
    diff = _change_template_ref(world)
    seen = copy.deepcopy(world.obj)
    for method in ("destroy_instance", "list_instances", "get_instance"):
        real = getattr(VastClient, method)

        async def _slow(self: VastClient, *a: Any, _real: Any = real, **kw: Any) -> Any:
            await asyncio.sleep(rng.uniform(0, 0.01))
            return await _real(self, *a, **kw)

        monkeypatch.setattr(VastClient, method, _slow)
    jobs = [
        world.run(instance.on_update, diff=diff),
        world.run(instance.sync_status),
        alert._do_recreate(namespace=NS, instance_name="inst", instance_obj=seen, logger=logger),
    ]
    rng.shuffle(jobs)
    await asyncio.gather(*jobs)
    _only_the_recorded_rental(world)
    assert world.creates() == 2
    assert world.status["resolvedTemplate"] == "tmpl2@1"


@pytest.mark.parametrize("spec", [SPEC, BLUE_GREEN], ids=["Recreate", "BlueGreen"])
async def test_replayed_update_keeps_what_the_timer_adopted(
    world: World, monkeypatch: pytest.MonkeyPatch, spec: dict[str, Any]
) -> None:
    world.obj["spec"] = dict(spec)
    await world.launch()
    diff = _change_template_ref(world)
    failed: list[int] = []

    def _guard() -> None:  # the lease cannot be read right after the create
        if world.creates() == 2 and not failed:
            failed.append(1)
            raise NotLeaderError("cannot confirm the lease: 503")

    monkeypatch.setattr(leadership, "guard", _guard)
    with pytest.raises(NotLeaderError):
        await world.run(instance.on_update, diff=diff)
    await world.run(instance.sync_status)
    await world.run(instance.on_update, diff=diff)
    await world.run(instance.sync_status)
    _only_the_recorded_rental(world)
    assert world.creates() == 2


async def test_lease_error_before_the_create_leaves_nothing_to_settle(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _guard() -> None:
        raise NotLeaderError("cannot confirm the lease: 503")

    with monkeypatch.context() as mp:
        mp.setattr(leadership, "guard", _guard)
        with pytest.raises(NotLeaderError):
            await world.run(instance.on_create)
    assert world.creates() == 0
    assert "operation" not in world.status
    await world.launch()  # at once, without the settle window


async def _late_first_create(world: World, monkeypatch: pytest.MonkeyPatch) -> int:
    """The first create fails, its record expires, then the rental shows up."""
    world.vast.faults.create_status = [503]
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    label = world.status["operation"]["label"]
    _settle_window(monkeypatch, 0)
    for offer in world.vast.offers.values():
        offer["rented"] = True
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    return world.manual_rental(label)


async def test_blocked_first_launch_is_reported(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = await _late_first_create(world, monkeypatch)
    for _ in range(2):
        with pytest.raises(OperationBlocked):
            await world.run(instance.on_create)
        await world.run(instance.sync_status)
    assert str(late) in world.status["operationBlocked"]


async def test_delete_after_a_forgotten_launch_does_not_leak(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = await _late_first_create(world, monkeypatch)
    with pytest.raises(kopf.TemporaryError, match=str(late)):
        await world.run(instance.on_delete)


async def test_surplus_rental_stops_a_replacement_before_the_destroy(world: World) -> None:
    serving = await world.launch()
    world.manual_rental(labels.rental_label("inst", "uid-inst", "lateop"))
    seen = copy.deepcopy(world.obj)
    diff = _change_template_ref(world)
    with pytest.raises(OperationBlocked):
        await world.run(instance.on_update, diff=diff)
    with pytest.raises(OperationBlocked):
        await alert._do_recreate(
            namespace=NS, instance_name="inst", instance_obj=seen, logger=logger)
    assert world.destroys() == []
    assert world.status["instanceId"] == serving


def test_blocked_event_does_not_hide_one_that_recreates() -> None:
    events = {"InstanceTerminated", "OperationBlocked"}
    gone = {"phase": "Failed", "message": "Instance 5 not found on Vast.ai", "instanceId": 5}
    before = {"lastObservedPhase": "Running", "lastObservedInstanceId": 5}
    blocked = {"status": {**gone, "operationBlocked": "x"}}
    assert alert._classify_event(events, before, blocked) == "InstanceTerminated"


async def test_delete_waits_until_the_rental_is_gone_from_the_account(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    iid = await world.launch()

    async def _nothing(self: VastClient, instance_id: int) -> None:
        return None

    monkeypatch.setattr(VastClient, "get_instance", _nothing)  # empty answer, still rented
    await world.run(instance.on_delete)
    assert world.destroys() == [iid]
    assert world.rentals == {}


async def test_delete_keeps_the_finalizer_while_the_rental_is_listed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Vast.ai said yes to the destroy but the machine is still on the bill."""
    iid = await world.launch()

    async def _accepted(self: VastClient, instance_id: int) -> None:
        return None

    with monkeypatch.context() as mp:
        mp.setattr(VastClient, "destroy_instance", _accepted)
        with pytest.raises(kopf.TemporaryError, match=f"still lists instances .{iid}."):
            await world.run(instance.on_delete)
    await world.run(instance.on_delete)
    assert world.rentals == {}


async def test_order_change_made_during_observe_only_is_applied_later(world: World) -> None:
    await world.launch()
    pool = copy.deepcopy(world.k8s.objects[("vastorders", "ord")]["status"])
    world.k8s.add("vastorders", "ord2", status=pool)
    world.obj["spec"] |= {"managementPolicy": "ObserveOnly", "orderRef": {"name": "ord2"}}
    diff = [kopf.DiffItem(
        kopf.DiffOperation.CHANGE, ("spec", "orderRef", "name"), "ord", "ord2")]
    await world.run(instance.on_update, diff=diff)
    assert world.creates() == 1
    del world.obj["spec"]["managementPolicy"]
    await world.run(instance.sync_status)
    assert world.status["resolvedOrder"].startswith("ord2@")
    _only_the_recorded_rental(world)


# ---------- Kubernetes API failures around a launch ----------


def _k8s_fails(
    world: World, monkeypatch: pytest.MonkeyPatch, method: str, status: int, times: int = 1
) -> None:
    real, left = getattr(world.k8s, method), [status] * times

    def _call(**kwargs: Any) -> Any:
        if left:
            raise ApiException(status=left.pop())
        return real(**kwargs)

    monkeypatch.setattr(world.k8s, method, _call)


PATCH_STATUS = "patch_namespaced_custom_object_status"


async def test_no_launch_when_the_object_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _k8s_fails(world, monkeypatch, "get_namespaced_custom_object", 500)
    with pytest.raises(LaunchRefused, match="cannot read VastInstance: 500"):
        await world.run(instance.on_create)
    assert world.creates() == 0


async def test_no_launch_when_the_intent_cannot_be_stored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _k8s_fails(world, monkeypatch, PATCH_STATUS, 500)
    with pytest.raises(LaunchRefused, match="cannot write the status: 500"):
        await world.run(instance.on_create)
    assert world.creates() == 0


async def test_unstored_result_stays_in_the_patch_and_is_adopted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The status write after the create fails: kopf gets the fields, and the
    record left on the server leads the next run to the same rental."""
    patch = _Patch()
    real = operations._write_status

    async def _fail_result(ref: Ref, fields: dict[str, Any], version: str | None) -> str | None:
        if "instanceId" in fields:
            raise LaunchRefused("cannot write the status: 500")
        return await real(ref, fields, version)

    with monkeypatch.context() as mp:
        mp.setattr(operations, "_write_status", _fail_result)
        await instance.on_create(
            patch=patch, namespace=NS, name="inst", uid="uid-inst", logger=logger)
    (iid,) = world.rentals
    assert patch.status["instanceId"] == iid
    assert "instanceId" not in world.status
    assert await world.launch() == iid
    assert world.creates() == 1


async def test_result_is_not_written_to_a_recreated_object(world: World) -> None:
    patch = _Patch()
    async with operations.exclusive(REF, patch):  # type: ignore[arg-type]
        patch.status["instanceId"] = 5
        world.obj["metadata"]["uid"] = "uid-new"
    assert world.status == {}
    assert patch.status == {}


async def test_record_changed_while_settling_is_checked_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.vast.faults.create_status = [503]
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    _settle_window(monkeypatch, 0)
    _k8s_fails(world, monkeypatch, PATCH_STATUS, 409)
    with pytest.raises(OperationPending, match="changed while settling"):
        await world.run(instance.on_create)
    await world.launch()
    assert len(world.rentals) == 1


# ---------- paths where a rental could be lost or paid twice ----------


async def test_ref_changed_back_drops_the_obsolete_replacement(world: World) -> None:
    world.obj["spec"] = dict(BLUE_GREEN)
    blue = await world.launch()
    diff = _change_template_ref(world)
    await world.run(instance.on_update, diff=diff)
    assert len(world.rentals) == 2
    world.obj["spec"]["templateRef"] = {"name": "tmpl"}
    await world.run(instance.on_update, diff=diff)
    assert list(world.rentals) == [blue]
    assert "rolloverInstanceId" not in world.status
    assert world.creates() == 2


async def test_ref_change_waits_for_a_surge_slot(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    surge.reset()
    world.obj["spec"] = {**BLUE_GREEN, "surge": {"group": "g", "maxSurge": 1}}
    monkeypatch.setattr(surge, "_list_siblings", lambda *_: [
        {"metadata": {"name": "g-1"}, "status": {"rolloverInstanceId": 5}}])
    blue = await world.launch()
    diff = _change_template_ref(world)
    with pytest.raises(kopf.TemporaryError, match="surge slot"):
        await world.run(instance.on_update, diff=diff)
    assert list(world.rentals) == [blue]


async def test_delete_leaves_a_recorded_rental_of_somebody_else(world: World) -> None:
    foreign = world.manual_rental(labels.rental_label("other", "uid-other", "op"))
    world.status.update(instanceId=foreign, launchAttempted=True)
    await world.run(instance.on_delete)
    assert list(world.rentals) == [foreign]


async def test_blocked_settle_is_reported_by_the_timer(world: World) -> None:
    await world.run(instance.on_create, crash=True)
    world.manual_rental(world.status["operation"]["label"])
    await world.run(instance.sync_status)
    assert "surplus" in world.status["operationBlocked"]
    assert world.destroys() == []


async def test_blocked_instance_reports_a_vanished_rental(world: World) -> None:
    serving = await world.launch()
    world.manual_rental(labels.rental_label("inst", "uid-inst", "lateop"))
    del world.rentals[serving]
    await world.run(instance.sync_status)
    assert world.status["phase"] == "Failed"
    assert "not found" in world.status["message"]
    assert world.creates() == 1


async def test_observe_only_without_a_rental(world: World) -> None:
    world.obj["spec"]["managementPolicy"] = "ObserveOnly"
    await world.run(instance.sync_status)
    assert "no rental" in world.status["message"]


async def _green_in_flight(world: World) -> tuple[int, int]:
    world.obj["spec"] = dict(BLUE_GREEN)
    blue = await world.launch()
    world.edit_template()
    await world.run(instance.sync_status)
    return blue, int(world.status["rolloverInstanceId"])


@pytest.mark.parametrize("id_lost", [False, True])
async def test_replacement_is_promoted_when_the_serving_rental_is_gone(
    world: World, id_lost: bool
) -> None:
    blue, green = await _green_in_flight(world)
    del world.rentals[blue]
    if id_lost:
        del world.status["instanceId"]
    await world.run(instance.sync_status)
    assert world.status["instanceId"] == green
    assert world.creates() == 2


async def test_restart_does_not_launch_when_the_destroy_fails(world: World) -> None:
    world.obj["spec"] |= {"restartPolicy": "Always", "minRestartIntervalSeconds": 0}
    serving = await world.launch()
    world.status["workerHealthy"] = False
    world.vast.faults.destroy_status = [500]
    with pytest.raises(kopf.TemporaryError, match="Destroy before restart failed"):
        await world.run(instance.sync_status)
    assert world.status["instanceId"] == serving
    assert world.creates() == 1


async def test_unreadable_template_is_not_drift(world: World) -> None:
    await world.launch()
    template = world.k8s.objects.pop(("vasttemplates", "tmpl"))
    await world.run(instance.sync_status)
    assert world.creates() == 1
    assert instance._live_template_marker(world.obj["spec"], NS) is None
    assert instance._live_template_marker({}, NS) is None
    assert not instance._check_template_drift({}, world.status, NS)
    instance._adopt_unchanged_template({}, world.status, _Patch(), NS)  # type: ignore[arg-type]
    world.k8s.objects[("vasttemplates", "tmpl")] = template


async def test_replacement_without_an_address_is_not_ready() -> None:
    hc = HealthCheckConfig.from_spec({"healthCheck": {"port": 80}})
    booting = InstanceState(id=1, status="loading", public_ip=None, ssh_port=None, dph_total=0)
    no_address = dataclasses.replace(booting, status="running")
    for state in (booting, no_address):
        assert await instance._replacement_ready(state, hc, True, 1, logger) == (False, None)
    assert await instance._replacement_ready(no_address, hc, False, 1, logger) == (True, None)


async def test_probe_result_of_a_replaced_worker_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status: dict[str, Any] = {
        "phase": "Running", "publicIp": "1.2.3.4", "instanceId": 1, "healthFailureCount": 2}

    async def _probe(url: str, *, timeout_seconds: float) -> tuple[bool, str]:
        status["instanceId"] = 2  # kopf's status is a live view
        return False, "refused"

    monkeypatch.setattr(instance, "probe", _probe)
    patch = _Patch()
    await instance.probe_health(
        name="inst", uid="uid-inst", spec={"healthCheck": {"port": 80}}, status=status, patch=patch, namespace=NS,
        logger=logger)
    assert patch.status == {}


# ---------- VastAlert recreate ----------


async def _alert_recreate(world: World) -> int | None:
    return await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=copy.deepcopy(world.obj), logger=logger)


async def test_alert_does_not_recreate_what_it_must_not_touch(world: World) -> None:
    await world.launch()
    world.obj["spec"]["managementPolicy"] = "ObserveOnly"
    assert await _alert_recreate(world) is None
    del world.obj["spec"]["managementPolicy"]
    world.status["operationBlocked"] = "needs a person"
    assert await _alert_recreate(world) is None
    assert world.destroys() == []


async def test_alert_does_not_launch_when_the_destroy_fails(world: World) -> None:
    await world.launch()
    world.vast.faults.destroy_status = [500]
    with pytest.raises(kopf.TemporaryError, match="Destroy before recreate failed"):
        await _alert_recreate(world)
    assert world.creates() == 1


async def test_alert_recreate_without_an_offer_is_retried(world: World) -> None:
    await world.launch()
    world.vast.offers.clear()
    with pytest.raises(kopf.TemporaryError, match="Recreate failed"):
        await _alert_recreate(world)


async def test_alert_cannot_read_the_instance(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _k8s_fails(world, monkeypatch, "get_namespaced_custom_object", 500)
    with pytest.raises(kopf.TemporaryError, match="Cannot read VastInstance"):
        alert._read_instance(NS, "inst")
    assert alert._read_instance(NS, "nobody") is None


async def test_new_alert_starts_with_zero_counters() -> None:
    patch = _Patch()
    await alert.on_create(patch=patch)
    assert patch.status == {"phase": "Watching", "recreateCount": 0}


# ---------- template policy at launch ----------


@pytest.mark.parametrize("enforce", [True, False])
async def test_env_override_the_template_does_not_allow(world: World, enforce: bool) -> None:
    template = world.k8s.objects[("vasttemplates", "tmpl")]
    template["spec"]["policy"] = {"enforce": enforce, "dynamicEnv": ["GPU_ID"]}
    world.obj["spec"]["envOverrides"] = {"OTHER": "x"}
    if enforce:
        with pytest.raises(kopf.TemporaryError, match="OTHER"):
            await world.run(instance.on_create)
        assert world.creates() == 0
    else:
        await world.launch()


async def test_unready_replacement_wait_is_cleared(world: World) -> None:
    await world.launch()
    world.status["replacementWait"] = "waiting for a surge slot"
    await world.run(instance.sync_status)
    assert "replacementWait" not in world.status


async def test_settle_during_an_outage_is_retried(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.run(instance.on_create, crash=True)

    async def _down(self: VastClient, max_age: float = 0.0) -> list[dict[str, Any]]:
        raise vast_client.VastAPIError("show_instances failed: 502")

    with monkeypatch.context() as mp:
        mp.setattr(VastClient, "list_instances", _down)
        await world.run(instance.sync_status)
    assert "operation" in world.status
    assert "operationBlocked" not in world.status
    await world.run(instance.sync_status)
    assert list(world.rentals) == [world.status["instanceId"]]


async def test_update_before_the_first_launch_leaves_it_to_on_create(world: World) -> None:
    diff = [kopf.DiffItem(kopf.DiffOperation.CHANGE, ("spec", "orderRef", "name"), "a", "ord")]
    await world.run(instance.on_update, diff=diff)
    assert world.creates() == 0
    assert "instanceId" not in world.status

"""Self-healing: pending relaunch, restartPolicy, single ownership of a relaunch.

Runs the real handlers against the in-memory world from test_e2e_recreate.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import kopf
import pytest

from vastai_operator.handlers import alert, instance
from vastai_operator.problems import current_problems
from vastai_operator.vast_client import VastAPIError, _is_not_found

from .test_e2e_recreate import (  # noqa: F401  (world/_api_key_env are fixtures)
    NS,
    FakeVast,
    _api_key_env,
    _apply,
    _create_instance_cr,
    _Patch,
    _seed_cr,
    _tick_alert,
    _tick_instance,
    _tick_order,
    world,
)

logger = logging.getLogger("self-heal")

ORDER = {"gpu": {"names": ["RTX_4090"]}, "price": {"maxPerHour": 0.5}}
ALWAYS = {"restartPolicy": "Always", "minRestartIntervalSeconds": 0}


def _inst(world: FakeVast) -> dict[str, Any]:  # noqa: F811
    return world.k8s[("vastinstances", "inst")]  # type: ignore[attr-defined,no-any-return]


def _new_template_version(world: FakeVast) -> None:  # noqa: F811
    """A real VastTemplate edit: new generation AND a new Vast.ai hash."""
    tmpl = world.k8s[("vasttemplates", "tmpl")]  # type: ignore[attr-defined]
    tmpl["metadata"]["generation"] = 2
    tmpl["status"]["vastTemplateHash"] = "hash-2"


def _ago(seconds: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=seconds)).isoformat()


async def _tick_instance_keep_patch(world: FakeVast) -> BaseException | None:  # noqa: F811
    """Like _tick_instance, but applies the patch even when the handler raises,
    which is what kopf does with a TemporaryError."""
    obj = _inst(world)
    patch = _Patch()
    raised: BaseException | None = None
    try:
        await instance.sync_status(
            patch=patch,
            namespace=NS, name="inst", uid="uid-inst", logger=logger,
        )
    except kopf.TemporaryError as exc:
        raised = exc
    _apply(obj, patch)
    return raised


async def _running(world: FakeVast, extra: dict[str, Any] | None = None) -> int:  # noqa: F811
    _seed_cr(world, order_spec=ORDER, alert_events=["InstanceTerminated"],
             instance_spec_extra=extra)
    world.add_offer("on-demand", offer_id=101, price=0.20)
    await _tick_order(world)
    await _create_instance_cr(world)
    await _tick_instance(world)
    assert _inst(world)["status"]["phase"] == "Running"
    return int(_inst(world)["status"]["instanceId"])


# ---------- _is_not_found ----------


class _Resp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _HTTPError(Exception):
    def __init__(self, msg: str, status_code: int | None = None) -> None:
        super().__init__(msg)
        if status_code is not None:
            self.response = _Resp(status_code)


URL_WITH_404 = "https://console.vast.ai/api/v0/instances/14045/?api_key=k404x"


def test_not_found_trusts_the_http_status_over_the_url() -> None:
    assert not _is_not_found(_HTTPError(f"500 Server Error for url: {URL_WITH_404}", 500))
    assert _is_not_found(_HTTPError(f"404 Client Error: Not Found for url: {URL_WITH_404}", 404))


def test_not_found_text_fallback_ignores_digits_inside_the_url() -> None:
    assert not _is_not_found(Exception(f"500 Server Error for url: {URL_WITH_404}"))
    assert not _is_not_found(Exception("instance 14045 timed out"))
    assert _is_not_found(Exception(f"404 Client Error for url: {URL_WITH_404}"))
    assert _is_not_found(Exception("instance not found"))


# ---------- pending relaunch (regardless of restartPolicy) ----------


async def test_failed_drift_recreate_is_relaunched_by_a_later_tick(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world)

    # Template changes while the market is empty: old rental destroyed, launch fails.
    _new_template_version(world)
    world.remove_offer("on-demand", 101)
    await _tick_order(world)
    assert await _tick_instance_keep_patch(world) is not None
    assert first_id in world.destroyed
    assert _inst(world)["status"].get("instanceId") is None

    # Still nothing to rent: the tick keeps trying instead of going quiet.
    assert await _tick_instance_keep_patch(world) is not None

    # An offer returns: the instance comes back without any VastAlert involved.
    world.add_offer("on-demand", offer_id=102, price=0.30)
    await _tick_order(world)
    assert await _tick_instance_keep_patch(world) is None
    status = _inst(world)["status"]
    assert status["instanceId"] not in (None, first_id)
    assert status["resolvedTemplate"] == "tmpl@2"
    assert len(world.create_calls) == 2


async def test_never_launched_instance_is_left_to_on_create(world: FakeVast) -> None:  # noqa: F811
    _seed_cr(world, order_spec=ORDER, alert_events=["InstanceTerminated"])
    world.add_offer("on-demand", offer_id=101, price=0.20)
    await _tick_order(world)

    await _tick_instance(world)  # on_create has not succeeded yet
    assert not world.create_calls


async def test_drift_keeps_the_rental_when_destroy_fails(
    world: FakeVast, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    first_id = await _running(world)
    _new_template_version(world)

    client = instance._client_for({}, instance.Ref(NS, "inst", "uid-inst"))

    async def _boom(instance_id: int) -> None:
        raise VastAPIError("destroy_instance failed: 500")

    monkeypatch.setattr(client, "destroy_instance", _boom)
    monkeypatch.setattr(instance, "_client_for", lambda spec, ref: client)

    assert await _tick_instance_keep_patch(world) is not None
    assert _inst(world)["status"]["instanceId"] == first_id  # not orphaned
    assert len(world.create_calls) == 1  # no second rental


async def test_ref_change_launch_failure_does_not_raise(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world)
    world.remove_offer("on-demand", 101)
    await _tick_order(world)

    obj = _inst(world)
    obj["status"]["resolvedTemplate"] = "old@1"
    patch = _Patch()
    diff = [("change", ("spec", "templateRef", "name"), "old", "tmpl")]

    class _D:
        def __init__(self, field: tuple[str, ...]) -> None:
            self.field = field

    # Must return normally: a raise would make kopf replay the diff and destroy
    # whatever the sync timer has relaunched in the meantime.
    await instance.on_update(
        diff=[_D(d[1]) for d in diff],
        patch=patch, namespace=NS, name="inst", uid="uid-inst", logger=logger,
    )
    _apply(obj, patch)
    assert first_id in world.destroyed
    assert obj["status"].get("instanceId") is None


# ---------- restartPolicy: Always ----------


async def test_always_relaunches_a_reclaimed_rental(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world, ALWAYS)
    world.reclaim(first_id)

    await _tick_instance(world)
    status = _inst(world)["status"]
    assert status["instanceId"] not in (None, first_id)
    assert status["restartCount"] == 1
    assert "not found" in status["lastRestartReason"]

    # The alert must not rent a second machine for the same instance.
    await _tick_alert(world)
    assert len(world.create_calls) == 2


async def test_never_leaves_a_reclaimed_rental_failed(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world)
    world.reclaim(first_id)

    await _tick_instance(world)
    assert _inst(world)["status"]["phase"] == "Failed"
    assert len(world.create_calls) == 1


async def test_always_replaces_an_unhealthy_worker(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world, ALWAYS)
    _inst(world)["status"]["workerHealthy"] = False

    await _tick_instance(world)
    status = _inst(world)["status"]
    assert first_id in world.destroyed
    assert status["instanceId"] not in (None, first_id)
    assert status.get("workerHealthy") is None
    assert status["lastRestartReason"] == "worker unhealthy"


async def test_always_waits_out_the_grace_period_for_a_stopped_rental(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world, ALWAYS)
    world.outbid(first_id)

    await _tick_instance(world)  # just stopped: a blip is not a reason
    await _tick_instance(world)
    assert _inst(world)["status"]["phase"] == "Stopped"
    assert len(world.create_calls) == 1

    _inst(world)["status"]["phaseTransitionTime"] = _ago(400)
    await _tick_instance(world)
    assert first_id in world.destroyed
    assert len(world.create_calls) == 2


async def test_min_restart_interval_backs_off(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world, {"restartPolicy": "Always"})  # default 300s floor
    world.reclaim(first_id)

    await _tick_instance(world)
    status = _inst(world)["status"]
    assert len(world.create_calls) == 1
    assert "backing off" in status["message"]

    status["lastLaunchTime"] = _ago(400)
    await _tick_instance(world)
    assert len(world.create_calls) == 2


async def test_alert_does_not_recreate_while_a_relaunch_is_pending(world: FakeVast) -> None:  # noqa: F811
    await _running(world)
    obj = _inst(world)
    obj["status"]["instanceId"] = None  # controller destroyed, launch failed

    new_id = await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=obj, logger=logger
    )
    assert new_id is None
    assert len(world.create_calls) == 1


# ---------- alert cooldown defers instead of dropping ----------


async def test_event_inside_cooldown_fires_once_the_cooldown_ends(world: FakeVast) -> None:  # noqa: F811
    await _running(world)
    alert_cr = world.k8s[("vastalerts", "al")]  # type: ignore[attr-defined]
    alert_cr["spec"]["events"] = ["WorkerUnhealthy"]
    alert_cr["status"] = {
        "lastEvent": "WorkerUnhealthy",
        "lastEventTime": _ago(10),
        "lastObservedWorkerHealthy": None,
    }
    _inst(world)["status"]["workerHealthy"] = False

    await _tick_alert(world)  # inside the 300s cooldown
    assert len(world.create_calls) == 1
    assert alert_cr["status"]["lastObservedWorkerHealthy"] is None  # edge kept

    alert_cr["status"]["lastEventTime"] = _ago(400)
    await _tick_alert(world)
    assert len(world.create_calls) == 2
    assert alert_cr["status"]["recreateCount"] == 1


# ---------- template edits that keep the hash ----------


async def test_template_edit_with_same_hash_is_not_drift(world: FakeVast) -> None:  # noqa: F811
    """policy/retainPrevious edits bump the generation but not the Vast.ai template."""
    first_id = await _running(world, ALWAYS)
    world.k8s[("vasttemplates", "tmpl")]["metadata"]["generation"] = 2  # type: ignore[attr-defined]

    await _tick_instance(world)
    status = _inst(world)["status"]
    assert status["instanceId"] == first_id
    assert first_id not in world.destroyed
    assert len(world.create_calls) == 1
    assert status["resolvedTemplate"] == "tmpl@2", "marker follows the generation"


async def test_template_edit_with_new_hash_is_drift(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world)
    _new_template_version(world)
    await _tick_instance(world)
    status = _inst(world)["status"]
    assert first_id in world.destroyed
    assert status["resolvedTemplateHash"] == "hash-2"


# ---------- container that never starts ----------

START_ERROR = 'Error response from daemon: exec: "python3 /x.py": no such file or directory'


async def test_container_start_error_is_failed_not_creating(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world)
    world.fail_start(first_id, START_ERROR)

    await _tick_instance(world)
    status = _inst(world)["status"]
    assert status["phase"] == "Failed"
    assert status["message"].startswith("Container failed to start:")
    assert "rental" not in status["message"].lower()  # must not read as RentalExpired
    assert len(world.create_calls) == 1


async def test_always_replaces_a_container_that_never_starts(world: FakeVast) -> None:  # noqa: F811
    first_id = await _running(world, ALWAYS)
    world.fail_start(first_id, START_ERROR)

    await _tick_instance(world)  # Failed now; grace period not over
    assert _inst(world)["status"]["phase"] == "Failed"
    _inst(world)["status"]["phaseTransitionTime"] = _ago(400)
    await _tick_instance(world)
    assert first_id in world.destroyed
    assert len(world.create_calls) == 2


# ---------- events for alerting ----------


async def test_a_rental_replaced_in_one_tick_leaves_its_event(
    world: FakeVast, kube_events: list[dict[str, Any]]  # noqa: F811
) -> None:
    _seed_cr(world, order_spec=ORDER, alert_events=[], instance_spec_extra=ALWAYS)
    world.add_offer("on-demand", offer_id=1, price=0.2)
    world.add_offer("on-demand", offer_id=2, price=0.3)
    await _tick_order(world)
    await _create_instance_cr(world)
    await _tick_instance(world)
    status = _inst(world)["status"]
    first = status["instanceId"]
    assert "lastEvents" not in status

    world.reclaim(first)
    await _tick_instance(world)
    assert status["instanceId"] != first
    assert current_problems(status) == set()  # nobody could see the loss any more
    assert set(status["lastEvents"]) == {"InstanceTerminated"}
    (event,) = kube_events
    assert (event["type"], event["reason"]) == ("Warning", "InstanceTerminated")
    assert event["message"] == f"Instance {first} not found on Vast.ai"
    assert event["object"]["metadata"]["name"] == "inst"


async def test_events_are_stamped_once_per_problem(
    world: FakeVast,  # noqa: F811
) -> None:
    _seed_cr(world, order_spec=ORDER, alert_events=[])
    world.add_offer("on-demand", offer_id=1, price=0.2)
    await _tick_order(world)
    await _create_instance_cr(world)
    await _tick_instance(world)
    status = _inst(world)["status"]

    world.instances[status["instanceId"]]["status"] = "stopped"
    await _tick_instance(world)
    stamp = status["lastEvents"]["InstanceStopped"]
    await _tick_instance(world)
    assert status["lastEvents"] == {"InstanceStopped": stamp}
    world.instances[status["instanceId"]]["status"] = "error"
    await _tick_instance(world)
    assert status["lastEvents"]["InstanceStopped"] == stamp
    assert set(status["lastEvents"]) == {"InstanceStopped", "InstanceFailed"}


@pytest.mark.parametrize(
    ("before", "after", "events"),
    [
        ({"workerHealthy": None}, {"workerHealthy": False}, {"WorkerUnhealthy"}),
        ({"workerHealthy": False}, {"workerHealthy": True}, {"WorkerHealthy"}),
        ({"workerHealthy": None}, {"workerHealthy": True}, set()),
        ({}, {"operationBlocked": "rental 9"}, {"OperationBlocked"}),
        ({"operationBlocked": "rental 9"}, {"operationBlocked": "rental 9"}, set()),
    ],
)
def test_note_events(before: dict[str, Any], after: dict[str, Any], events: set[str]) -> None:
    patch = _Patch()
    patch.status.update(after)
    instance._note_events({"phase": "Running", "instanceId": 1, **before}, patch, instance.Ref(NS, "inst", "u"))
    assert set(patch.status.get("lastEvents") or {}) == events

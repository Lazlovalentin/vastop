"""Rentals that never reach Running: handlers and the real SDK over fakevast."""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import copy
import datetime as dt
from pathlib import Path
from typing import Any

import kopf
import pytest
import yaml

from tests.test_operations import BLUE_GREEN, NS, REF, SPEC, World, _Patch, logger, world  # noqa: F401
from vastai_operator import launch_timeout
from vastai_operator.handlers import alert, instance
from vastai_operator.problems import current_problems
from vastai_operator.vast_client import InstanceState

ALWAYS = {**SPEC, "restartPolicy": "Always", "minRestartIntervalSeconds": 0}
LATE = {"LaunchTimedOut"}


def _ago(seconds: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=seconds)).isoformat()


async def _stuck(world: World, spec: dict[str, Any] | None = None, age: float = 1900) -> int:
    """A rental launched ``age`` seconds ago whose host is still loading."""
    world.vast.faults.boot_seconds = 9999
    world.obj["spec"] = dict(spec or SPEC)
    rental = await world.launch()
    await world.run(instance.sync_status)
    assert world.status["phase"] == "Creating"
    assert not current_problems(world.status)
    world.status["lastLaunchTime"] = _ago(age)
    return rental


async def _tick(world: World) -> set[str]:
    await world.run(instance.sync_status)
    return current_problems(world.status)


def _offers(world: World) -> list[dict[str, Any]]:
    order = world.k8s.objects[("vastorders", "ord")]
    offers: list[dict[str, Any]] = order["status"]["matchingOffers"]
    return offers


# ---------- the problem ----------


async def test_never_reports_and_keeps_the_rental(world: World) -> None:
    rental = await _stuck(world)
    assert await _tick(world) == LATE
    assert world.status["lastEvents"]["LaunchTimedOut"]
    assert "Not running within 1800s; Vast status: loading" in world.status["message"]
    assert world.status["instanceId"] == rental
    assert (world.creates(), world.destroys()) == (1, [])


@pytest.mark.parametrize(("limit", "expected"), [(None, set()), (600, LATE), (3600, set())])
async def test_the_limit_is_the_spec_field(
    world: World, limit: int | None, expected: set[str]
) -> None:
    spec = SPEC if limit is None else {**SPEC, "launchTimeoutSeconds": limit}
    await _stuck(world, spec, age=1700)
    assert await _tick(world) == expected


async def test_a_rental_that_comes_up_late_is_no_problem_any_more(world: World) -> None:
    rental = await _stuck(world)
    assert await _tick(world) == LATE
    world.vast.patch_instance(rental, {"actual_status": "running"})
    assert await _tick(world) == set()
    assert not world.status.get("launchTimedOut")


async def test_running_during_a_downtime_of_the_operator(world: World) -> None:
    """The stored phase is still Creating; only what Vast.ai says now counts."""
    rental = await _stuck(world, ALWAYS, age=90000)
    world.vast.patch_instance(rental, {"actual_status": "running"})
    assert current_problems(world.status) == set()
    assert await _tick(world) == set()
    assert world.status["instanceId"] == rental
    assert world.destroys() == []


async def test_without_a_launch_time_the_limit_starts_now(world: World) -> None:
    await _stuck(world)
    for field in ("lastLaunchTime", "phaseTransitionTime"):
        world.status.pop(field)
    assert await _tick(world) == set()
    world.status["phaseTransitionTime"] = _ago(1900)
    assert await _tick(world) == LATE


@pytest.mark.parametrize("known", [True, False])
async def test_a_rental_that_ran_gets_the_whole_limit_again(world: World, known: bool) -> None:
    rental = await world.launch()
    await world.run(instance.sync_status)
    assert world.status["phase"] == "Running"
    world.obj["spec"] = dict(ALWAYS)
    world.status["lastLaunchTime"] = _ago(90000)
    if not known:  # it ran before this version of the operator
        world.status.pop("lastRunningInstanceId")
    world.vast.faults.boot_seconds = 9999
    world.vast.patch_instance(rental, {"actual_status": "loading"})
    assert await _tick(world) == set()
    assert await _tick(world) == set()
    assert world.destroys() == []
    world.status["phaseTransitionTime"] = _ago(1900)
    await _tick(world)
    assert world.destroys() == [rental]


def test_an_empty_actual_status_is_not_running() -> None:
    raw = {"id": 1, "actual_status": None, "intended_status": "running"}
    assert InstanceState.from_api(raw).status == "unknown"
    assert InstanceState.from_api({**raw, "intended_status": "stopped"}).status == "stopped"


# ---------- restartPolicy Always ----------


async def test_always_moves_to_another_machine(world: World) -> None:
    _offers(world).insert(0, {"id": 4, "pricePerHour": 0.01, "machineId": 10, "hostId": 100})
    world.vast.add_offer({"id": 4, "dph_total": 0.01})
    old = await _stuck(world, {**ALWAYS, "orderRef": {"name": "ord", "offerId": 1}})
    assert world.status["machineId"] == 10
    assert await _tick(world) == set()
    assert world.destroys() == [old]
    assert world.status["offerId"] == 2, "offer 4 is the same machine"
    assert world.status["lastRestartReason"] == "not running within 1800s"
    assert world.status["lastEvents"]["LaunchTimedOut"], "the alert must still fire"
    await _tick(world)
    assert world.creates() == 2, "the new rental has its own limit"


async def test_always_waits_for_the_restart_interval(world: World) -> None:
    await _stuck(world, {**ALWAYS, "minRestartIntervalSeconds": 3600})
    assert await _tick(world) == LATE
    assert "backing off" in world.status["message"]
    assert world.destroys() == []


async def test_no_other_machine_keeps_the_rental(world: World) -> None:
    rental = await _stuck(world, ALWAYS)
    others = _offers(world)[1:]
    del _offers(world)[1:]
    for _ in range(3):
        assert await _tick(world) == LATE
    assert "keeping the rental" in world.status["message"]
    assert (world.creates(), world.destroys()) == (1, [])
    _offers(world).extend(others)
    assert await _tick(world) == set()
    assert world.destroys() == [rental]


async def test_failed_destroy_rents_nothing(world: World) -> None:
    rental = await _stuck(world, ALWAYS)
    world.vast.faults.destroy_status = [500]
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.sync_status)
    assert world.status["instanceId"] == rental
    assert world.creates() == 1
    await _tick(world)
    assert world.creates() == 2


async def test_unusable_template_keeps_the_rental(world: World) -> None:
    rental = await _stuck(world, ALWAYS)
    del world.k8s.objects[("vasttemplates", "tmpl")]
    assert await _tick(world) == LATE
    assert world.status["instanceId"] == rental
    assert world.destroys() == []


async def test_a_blocked_operation_only_reports(world: World) -> None:
    await _stuck(world, ALWAYS)
    world.manual_rental("vastop/inst/uid-inst/other")
    world.status["operationBlocked"] = "surplus rentals"
    problems = await _tick(world)
    assert "LaunchTimedOut" in problems
    assert world.destroys() == []


async def test_a_blue_green_in_flight_is_left_alone(world: World) -> None:
    blue = await world.launch()
    await world.run(instance.sync_status)
    world.obj["spec"] = {**ALWAYS, "updateStrategy": BLUE_GREEN["updateStrategy"]}
    world.vast.faults.boot_seconds = 9999
    world.edit_template()
    await world.run(instance.sync_status)
    green = world.status["rolloverInstanceId"]
    world.vast.patch_instance(blue, {"actual_status": "loading"})
    await _tick(world)
    world.status["phaseTransitionTime"] = _ago(1900)
    assert await _tick(world) == LATE
    assert set(world.rentals) == {blue, green}
    world.vast.patch_instance(green, {"actual_status": "running"})
    assert await _tick(world) == set()
    assert world.status["instanceId"] == green


def test_elsewhere_with_a_version_and_an_unknown_machine(world: World) -> None:
    """An old rental has no recorded machine; a version needs no VastTemplate."""
    del world.k8s.objects[("vasttemplates", "tmpl")]
    spec = {**SPEC, "templateRef": {"name": "media", "version": "1.0.0"}}
    where = launch_timeout.elsewhere(spec, {"instanceId": 1}, REF)
    assert where == {"exclude_offers": set(), "exclude_hosts": set(), "avoid_offers": set()}


# ---------- ObserveOnly ----------


async def test_observe_only_reports_its_own_rental(world: World) -> None:
    await _stuck(world, ALWAYS)
    world.obj["spec"]["managementPolicy"] = "ObserveOnly"
    assert await _tick(world) == LATE
    assert (world.creates(), world.destroys()) == (1, [])


async def test_observe_only_counts_from_the_first_sight_of_a_foreign_rental(world: World) -> None:
    world.vast.faults.boot_seconds = 9999
    first, second = world.manual_rental(None), world.manual_rental(None, offer=98)
    world.obj["spec"] = {**ALWAYS, "managementPolicy": "ObserveOnly", "externalInstanceId": first}
    assert await _tick(world) == set()
    world.status["phaseTransitionTime"] = _ago(1900)
    assert await _tick(world) == LATE
    world.obj["spec"]["externalInstanceId"] = second
    assert await _tick(world) == set(), "another rental, another clock"
    assert world.destroys() == []


# ---------- VastAlert ----------


def _event(prev: dict[str, Any], status: dict[str, Any]) -> str | None:
    seen = {"lastObservedPhase": "Creating", "lastObservedInstanceId": 1, **prev}
    current = {"status": {"phase": "Creating", "instanceId": 1, **status}}
    return alert._classify_event(LATE, seen, current)


def test_alert_fires_once_per_timeout() -> None:
    assert _event({}, {}) is None
    assert _event({}, {"launchTimedOut": True}) == "LaunchTimedOut"
    assert _event({"lastObservedLaunchTimedOut": True}, {"launchTimedOut": True}) is None


async def _recreate(world: World) -> int | None:
    return await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=world.obj, logger=logger
    )


async def _watch(status: dict[str, Any]) -> None:
    """One poll of a VastAlert, with its status stored even when it raises."""
    patch = _Patch()
    spec = {"instanceRef": {"name": "inst"}, "events": ["LaunchTimedOut"],
            "actions": {"recreate": True}, "pollIntervalSeconds": 0}
    try:
        await alert.watch(spec=spec, status=dict(status), patch=patch, namespace=NS, logger=logger)
    finally:
        status.update(patch.status)


async def test_alert_recreates_on_another_machine(world: World) -> None:
    old = await _stuck(world)
    seen: dict[str, Any] = {}
    await _watch(seen)
    assert world.destroys() == []
    await _tick(world)
    await _watch(seen)
    assert world.destroys() == [old]
    assert seen["recreateCount"] == 1
    assert world.status["instanceId"] == seen["lastObservedInstanceId"]
    assert world.status["offerId"] == 2
    assert current_problems(world.status) == set()


async def test_alert_leaves_it_to_the_controller(world: World) -> None:
    await _stuck(world, {**ALWAYS, "minRestartIntervalSeconds": 3600})
    await _tick(world)
    assert await _recreate(world) is None
    assert world.destroys() == []


async def test_alert_reads_the_rental_before_it_destroys(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    rental = await _stuck(world)
    await _tick(world)
    world.vast.patch_instance(rental, {"actual_status": "running"})
    assert await _recreate(world) is None

    async def _down(*_: Any) -> None:
        raise alert.VastAPIError("down")

    monkeypatch.setattr(alert.VastClient, "get_instance", _down)
    with pytest.raises(kopf.TemporaryError, match="Cannot read the rental"):
        await _recreate(world)
    assert world.destroys() == []


@pytest.mark.parametrize("problem", ["LaunchTimedOut", "WorkerUnhealthy"])
async def test_alert_keeps_a_rental_that_recovered_before_the_lock(
    world: World, problem: str
) -> None:
    rental = await _stuck(world)
    await _tick(world)
    seen = copy.deepcopy(world.obj)
    if problem == "WorkerUnhealthy":
        seen["status"].update(phase="Running", launchTimedOut=None, workerHealthy=False)
    assert current_problems(seen["status"]) == {problem}
    world.vast.patch_instance(rental, {"actual_status": "running"})
    assert await _tick(world) == set()
    assert await alert._do_recreate(
        namespace=NS, instance_name="inst", instance_obj=seen, logger=logger
    ) is None
    assert world.destroys() == []


async def test_alert_keeps_the_rental_without_another_offer(world: World) -> None:
    await _stuck(world)
    await _tick(world)
    others = _offers(world)[1:]
    del _offers(world)[1:]
    seen: dict[str, Any] = {}
    with pytest.raises(kopf.TemporaryError):
        await _watch(seen)
    assert world.destroys() == []
    _offers(world).extend(others)
    await _watch(seen)
    assert world.status["offerId"] == 2, "the recreate is retried"


# ---------- CRD ----------


def test_crd_field_has_no_default() -> None:
    crd = yaml.safe_load(Path("deploy/crds/vastinstance-crd.yaml").read_text())
    schema = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]
    field = schema["spec"]["properties"]["launchTimeoutSeconds"]
    assert field["minimum"] == 60
    assert "default" not in field

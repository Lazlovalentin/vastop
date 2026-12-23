"""Leader Lease: who may act, how it is lost, and that a loser cannot pay."""

from __future__ import annotations

import copy
import dataclasses
from typing import Any

import pytest
from kubernetes import client as k8s_client
from kubernetes.client import ApiException

from vastai_operator import leadership
from vastai_operator.config import CONFIG
from vastai_operator.leadership import Elector, NotLeaderError
from vastai_operator.vast_client import VastAPIError, VastClient


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class LeaseApi:
    """One Lease with resourceVersion checks, shared by several electors."""

    def __init__(self) -> None:
        self.lease: Any = None
        self.version = 0
        self.down = False

    def _store(self, body: Any) -> Any:
        self.version += 1
        self.lease = copy.deepcopy(body)
        self.lease.metadata.resource_version = str(self.version)
        return copy.deepcopy(self.lease)

    def _check(self) -> None:
        if self.down:
            raise OSError("no route to API server")

    def read_namespaced_lease(self, name: str, ns: str, **_: Any) -> Any:
        self._check()
        if self.lease is None:
            raise ApiException(status=404)
        return copy.deepcopy(self.lease)

    def create_namespaced_lease(self, ns: str, body: Any, **_: Any) -> Any:
        self._check()
        if self.lease is not None:
            raise ApiException(status=409)
        return self._store(body)

    def replace_namespaced_lease(self, name: str, ns: str, body: Any, **_: Any) -> Any:
        self._check()
        if body.metadata.resource_version != self.lease.metadata.resource_version:
            raise ApiException(status=409)
        return self._store(body)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def api() -> LeaseApi:
    return LeaseApi()


def _elector(api: LeaseApi, clock: Clock, identity: str) -> Elector:
    return Elector(
        api, namespace="sys", name="op", identity=identity,
        duration=30, renew_deadline=20, retry_period=5, clock=clock,
    )


def test_first_wins_and_second_waits(api: LeaseApi, clock: Clock) -> None:
    a, b = _elector(api, clock, "a"), _elector(api, clock, "b")
    assert a.try_acquire()
    assert not b.try_acquire()
    a.guard()
    with pytest.raises(NotLeaderError):
        b.guard()


def test_a_renewed_lease_never_expires(api: LeaseApi, clock: Clock) -> None:
    a, b = _elector(api, clock, "a"), _elector(api, clock, "b")
    a.try_acquire()
    for _ in range(20):
        clock.now += 5
        assert a.try_acquire()
        assert not b.try_acquire()


def test_standby_takes_over_only_after_the_full_duration(api: LeaseApi, clock: Clock) -> None:
    a, b = _elector(api, clock, "a"), _elector(api, clock, "b")
    a.try_acquire()
    assert not b.try_acquire()  # starts b's own clock on this record
    clock.now += 29
    assert not b.try_acquire()
    clock.now += 2
    assert b.try_acquire()
    b.guard()


def test_paused_leader_cannot_act_or_take_the_lease_back(api: LeaseApi, clock: Clock) -> None:
    """T13: a stopped process wakes up after somebody else took over."""
    a, b = _elector(api, clock, "a"), _elector(api, clock, "b")
    a.try_acquire()
    b.try_acquire()
    clock.now += 31
    b.try_acquire()
    with pytest.raises(NotLeaderError, match="not renewed"):
        a.guard()
    assert not a.try_acquire()
    b.release()
    assert not a.try_acquire(), "a process that lost its term must restart to compete"


def test_guard_sees_a_new_holder_before_the_deadline(api: LeaseApi, clock: Clock) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    api.lease.spec.holder_identity = "b"
    with pytest.raises(NotLeaderError, match="held by b"):
        a.guard()


def test_guard_checks_the_term_not_only_the_name(api: LeaseApi, clock: Clock) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    api.lease.spec.lease_transitions = 7
    with pytest.raises(NotLeaderError):
        a.guard()


def test_api_partition_stops_writes_at_once(api: LeaseApi, clock: Clock) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    api.down = True
    with pytest.raises(NotLeaderError, match="cannot confirm"):
        a.guard()
    api.down = False
    a.guard()  # a short outage within the deadline is survivable


def test_release_hands_over_without_waiting(api: LeaseApi, clock: Clock) -> None:
    a, b = _elector(api, clock, "a"), _elector(api, clock, "b")
    a.try_acquire()
    a.release()
    assert b.try_acquire()
    with pytest.raises(NotLeaderError):
        a.guard()


def test_deleted_lease_is_not_recreated_by_the_old_holder(api: LeaseApi, clock: Clock) -> None:
    a, b = _elector(api, clock, "a"), _elector(api, clock, "b")
    a.try_acquire()
    api.lease = None
    assert not a.try_acquire()
    assert b.try_acquire()


def test_two_standbys_race_for_an_expired_lease(api: LeaseApi, clock: Clock) -> None:
    b, c = _elector(api, clock, "b"), _elector(api, clock, "c")
    _elector(api, clock, "a").try_acquire()
    b.try_acquire()
    c.try_acquire()
    clock.now += 31
    stale = api.read_namespaced_lease("op", "sys")
    assert b.try_acquire()
    api_read, api.read_namespaced_lease = api.read_namespaced_lease, lambda *a, **k: stale  # type: ignore[method-assign]
    assert not c.try_acquire(), "the write must fail on the old resourceVersion"
    api.read_namespaced_lease = api_read  # type: ignore[method-assign]
    b.guard()


def test_renewal_loop_ends_when_someone_else_holds_it(api: LeaseApi, clock: Clock) -> None:
    a = _elector(api, clock, "a")
    a.retry_period = 0.001
    a.try_acquire()
    api.lease.spec.holder_identity = "b"
    a.renew_until_lost()  # returns instead of looping
    assert not a.released


def test_renewal_loop_ends_when_the_api_stays_down(api: LeaseApi) -> None:
    a = Elector(
        api, namespace="s", name="n", identity="a",
        duration=0.3, renew_deadline=0.2, retry_period=0.01,
    )
    a.try_acquire()
    api.down = True
    a.renew_until_lost()
    assert not a.fresh


def test_losing_the_lease_exits_the_process(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes: list[int] = []
    monkeypatch.setattr(leadership.os, "_exit", codes.append)
    a = _elector(api, clock, "a")
    a.retry_period = 0.001
    a.try_acquire()
    api.lease.spec.holder_identity = "b"
    leadership._renew_or_exit(a)
    assert codes == [1]


def test_a_clean_stop_does_not_exit_with_an_error(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes: list[int] = []
    monkeypatch.setattr(leadership.os, "_exit", codes.append)
    a = _elector(api, clock, "a")
    a.try_acquire()
    a.release()
    leadership._renew_or_exit(a)
    assert codes == []


@pytest.mark.parametrize("timings", [(30, 30, 5), (30, 20, 20), (10, 20, 5)])
def test_unsafe_timings_are_refused(api: LeaseApi, timings: tuple[int, int, int]) -> None:
    with pytest.raises(ValueError, match="retry < renew deadline < duration"):
        Elector(api, namespace="s", name="n", identity="a", duration=timings[0],
                renew_deadline=timings[1], retry_period=timings[2])


async def test_start_blocks_until_the_lease_is_free(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    holder = _elector(api, clock, "other")
    holder.try_acquire()
    monkeypatch.setattr(k8s_client, "CoordinationV1Api", lambda: api)
    monkeypatch.setattr(leadership, "_elector", None)
    monkeypatch.setattr(leadership, "_renew_or_exit", lambda _e: None)
    config = dataclasses.replace(
        CONFIG, lease_namespace="sys", lease_name="op", lease_duration_seconds=1.0,
        lease_renew_deadline_seconds=0.5, lease_retry_seconds=0.01,
    )
    task = asyncio.create_task(leadership.start(config))
    await asyncio.sleep(0.1)
    assert not task.done()
    assert leadership._elector is None
    holder.release()
    await asyncio.wait_for(task, 2)
    leadership.guard()


async def test_without_a_namespace_there_is_no_election(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leadership, "_elector", None)
    await leadership.start(dataclasses.replace(CONFIG, lease_namespace=""))
    leadership.guard()


# ---------- every Vast.ai write is guarded ----------

_CREATE = {
    "offer_id": 1, "image": "i", "disk_gb": 1, "env": None, "onstart": None, "ssh_key": None,
}
_TEMPLATE = {
    "name": "n", "image": "i", "runtype": "ssh", "disk_gb": 1, "env": None, "ports": None,
    "onstart": None, "description": None, "private": True, "image_login": None,
}


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("create_instance", _CREATE),
        ("destroy_instance", {"instance_id": 42}),
        ("create_template", _TEMPLATE),
        ("delete_template", {"template_id": 1}),
        ("create_env_var", {"name": "a", "value": "b"}),
        ("update_env_var", {"name": "a", "value": "b"}),
        ("delete_env_var", {"name": "a"}),
    ],
)
async def test_a_standby_cannot_write(
    method: str, kwargs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refuse() -> None:
        raise NotLeaderError("standby")

    sent: list[str] = []
    client = VastClient(api_key="k", owner_uid="u")
    for name in dir(client._sdk):
        if name.startswith(("create_", "destroy_", "delete_", "update_")) and callable(
            getattr(client._sdk, name)
        ):
            monkeypatch.setattr(
                client._sdk, name, lambda _n=name, **_k: sent.append(_n), raising=False
            )
    monkeypatch.setattr(leadership, "guard", _refuse)
    with pytest.raises(NotLeaderError):
        await getattr(client, method)(**kwargs)
    assert sent == []


async def test_a_result_that_arrives_after_losing_the_lease_is_not_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next leader settles this create; this process must not record it."""
    answers = iter([None, NotLeaderError("gone")])

    def _guard() -> None:
        outcome = next(answers)
        if outcome:
            raise outcome

    monkeypatch.setattr(leadership, "guard", _guard)
    client = VastClient(api_key="k")
    with pytest.raises(NotLeaderError):
        await client.create_instance(**_CREATE)


async def test_api_errors_are_still_translated(monkeypatch: pytest.MonkeyPatch) -> None:
    client = VastClient(api_key="k")

    def _boom(**_: Any) -> None:
        raise RuntimeError("503")

    monkeypatch.setattr(client._sdk, "create_env_var", _boom)
    with pytest.raises(VastAPIError, match="create_env_var failed"):
        await client.create_env_var("a", "b")


# ---------- rare paths of the renewal loop ----------


def test_timings_that_cannot_work_are_refused(api: LeaseApi) -> None:
    with pytest.raises(ValueError, match="retry < renew deadline < duration"):
        Elector(api, namespace="n", name="l", identity="a", duration=10, renew_deadline=10,
                retry_period=5)


def test_deleted_lease_is_not_recreated_by_its_former_holder(
    api: LeaseApi, clock: Clock
) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    api.lease = None
    assert not a.try_acquire()


def test_one_dropped_request_does_not_cost_a_launch(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    real, failures = api.read_namespaced_lease, [OSError("reset")]

    def _flaky(*args: Any, **kwargs: Any) -> Any:
        if failures:
            raise failures.pop()
        return real(*args, **kwargs)

    monkeypatch.setattr(api, "read_namespaced_lease", _flaky)
    a.guard()


def _loop(elector: Elector, monkeypatch: pytest.MonkeyPatch, clock: Clock, step: float) -> list[float]:
    """Run renew_until_lost with the clock instead of real sleeping."""
    ticks: list[float] = []

    def _wait(_timeout: float) -> bool:
        clock.now += step
        ticks.append(clock.now)
        assert len(ticks) < 50, "the loop does not end"
        return False

    monkeypatch.setattr(elector._stop, "wait", _wait)
    elector.renew_until_lost()
    return ticks


def test_leader_gives_up_when_the_api_stays_down(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    api.down = True
    assert len(_loop(a, monkeypatch, clock, 5)) == 4  # 20 s renew deadline
    assert not a.fresh


def test_write_conflict_is_not_a_lost_lease(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    real, conflicts = api.replace_namespaced_lease, [1]

    def _replace(*args: Any, **kwargs: Any) -> Any:
        if conflicts:
            conflicts.pop()
            raise ApiException(status=409)
        api.lease.spec.holder_identity = "b"  # now somebody else really has it
        api.lease.metadata.resource_version = "99"
        return real(*args, **kwargs)

    monkeypatch.setattr(api, "replace_namespaced_lease", _replace)
    assert len(_loop(a, monkeypatch, clock, 1)) >= 2
    assert conflicts == []


def test_release_without_an_api_only_logs(
    api: LeaseApi, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    a, never = _elector(api, clock, "a"), _elector(api, clock, "never")
    a.try_acquire()
    api.down = True
    a.release()
    never.release()
    assert "will expire" in caplog.text
    assert not a.fresh
    assert a.released


def test_release_leaves_a_new_holder_alone(api: LeaseApi, clock: Clock) -> None:
    a = _elector(api, clock, "a")
    a.try_acquire()
    api.lease.spec.holder_identity = "b"
    a.release()
    assert api.lease.spec.holder_identity == "b"


async def test_start_waits_until_the_api_answers_and_stop_releases(
    api: LeaseApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leadership, "_elector", None)
    monkeypatch.setattr(leadership.k8s_client, "CoordinationV1Api", lambda: api)
    api.down = True

    async def _sleep(_seconds: float) -> None:
        api.down = False

    monkeypatch.setattr(leadership.asyncio, "sleep", _sleep)
    await leadership.start(dataclasses.replace(CONFIG, lease_namespace="sys"))
    leadership.guard()
    assert api.lease.spec.holder_identity
    await leadership.stop()
    assert not api.lease.spec.holder_identity


def test_only_the_lease_holder_is_active(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leadership, "_elector", None)
    monkeypatch.setattr(leadership, "_started", False)
    assert not leadership.is_active()  # a standby still waits in start()
    monkeypatch.setattr(leadership, "_started", True)
    assert leadership.is_active()  # leader election is off

    holder = _elector(api, clock, "a")
    assert holder.try_acquire()
    monkeypatch.setattr(leadership, "_elector", holder)
    assert leadership.is_active()
    clock.now += holder.renew_deadline
    assert not leadership.is_active()


async def test_operator_without_a_lease_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leadership, "_elector", None)
    monkeypatch.setattr(leadership, "_started", False)
    await leadership.start(dataclasses.replace(CONFIG, lease_namespace=""))
    assert leadership.is_active()


def test_api_errors_do_not_look_like_a_free_or_a_taken_lease(
    api: LeaseApi, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(*_: Any, **__: Any) -> Any:
        raise ApiException(status=500)

    a = _elector(api, clock, "a")
    for call in ("create_namespaced_lease", "read_namespaced_lease"):
        with monkeypatch.context() as mp:
            mp.setattr(api, call, _broken)
            with pytest.raises(ApiException):
                a.try_acquire()
    assert api.lease is None
    with pytest.raises(NotLeaderError):
        a.guard()


async def test_stop_without_a_lease_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leadership, "_elector", None)
    await leadership.stop()

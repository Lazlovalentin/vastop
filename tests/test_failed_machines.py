"""Machines that failed rank last for every launch through the same VastOrder."""

from __future__ import annotations

import datetime as dt
import logging
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from kubernetes.client import ApiException

from tests import test_e2e_recreate as e2e
from tests.fake_k8s import FakeK8s
from tests.test_blue_green import BG_SPEC, _Client, _in_flight, _probe, _state
from tests.test_group import FakeCustom, _children, _run
from tests.test_group import _order as _group_order
from tests.test_placement import _offer, _offers
from vastai_operator import config, failed_machines, operations, resolver, surge
from vastai_operator.handlers import instance, order
from vastai_operator.placement import REJECT_HOST, REJECT_MACHINE, Placement, place_with_fallback
from vastai_operator.problems import WRONG_TEMPLATE, machine_at_fault
from vastai_operator.vast_client import InstanceState, Offer

world = e2e.world
_api_key_env = e2e._api_key_env
log = logging.getLogger("failed-machines")


def _ago(**delta: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(**delta)).isoformat()


def _failed(machine_id: int, **delta: float) -> dict[str, Any]:
    return {"machineId": machine_id, "reason": "x", "failedAt": _ago(**delta)}


def _rental(machine_id: int | None = 7, **extra: Any) -> dict[str, Any]:
    return {"machineId": machine_id, "hostId": 70, "resolvedOrder": "ord@1#101", **extra}


@pytest.fixture
def k8s(monkeypatch: pytest.MonkeyPatch) -> FakeK8s:
    fake = FakeK8s()
    fake.add("vastorders", "ord")
    monkeypatch.setattr(failed_machines, "_custom", lambda: fake)
    return fake


def _entries(k8s: FakeK8s) -> list[dict[str, Any]]:
    return k8s.objects[("vastorders", "ord")]["status"].get("failedMachines", [])


def _set_ttl(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    changed = replace(config.CONFIG, failed_machine_seconds=seconds)
    monkeypatch.setattr(failed_machines, "CONFIG", changed)


# ---------- the memory ----------


async def test_entry_has_machine_host_reason_and_time(k8s: FakeK8s) -> None:
    await failed_machines.remember("ns", _rental(), "worker unhealthy")
    (entry,) = _entries(k8s)
    assert {k: entry[k] for k in ("machineId", "hostId", "reason")} == {
        "machineId": 7, "hostId": 70, "reason": "worker unhealthy",
    }
    assert failed_machines.recent({"failedMachines": [entry]}) == {7: entry["failedAt"]}


async def test_unknown_host_is_left_out(k8s: FakeK8s) -> None:
    await failed_machines.remember("ns", _rental(hostId=None), "x")
    assert "hostId" not in _entries(k8s)[0]


async def test_one_entry_per_machine_and_expired_ones_go(k8s: FakeK8s) -> None:
    k8s.objects[("vastorders", "ord")]["status"]["failedMachines"] = [
        _failed(1, hours=25), _failed(7, hours=3), _failed(2, hours=2),
    ]
    await failed_machines.remember("ns", _rental(), "again")
    assert [(e["machineId"], e["reason"]) for e in _entries(k8s)] == [(2, "x"), (7, "again")]


async def test_list_is_bounded(k8s: FakeK8s) -> None:
    k8s.objects[("vastorders", "ord")]["status"]["failedMachines"] = [
        _failed(100 + i, minutes=60 - i) for i in range(failed_machines.MAX_ENTRIES)
    ]
    await failed_machines.remember("ns", _rental(), "r" * 1000)
    entries = _entries(k8s)
    assert len(entries) == failed_machines.MAX_ENTRIES
    assert entries[0]["machineId"] == 101 and entries[-1]["machineId"] == 7
    assert len(entries[-1]["reason"]) == 200


@pytest.mark.parametrize("status", [_rental(None), _rental(resolvedOrder=None), {}])
async def test_nothing_to_remember(k8s: FakeK8s, status: dict[str, Any]) -> None:
    await failed_machines.remember("ns", status, "x")
    assert k8s.status_patches == []


async def test_zero_turns_it_off(k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_ttl(monkeypatch, 0)
    await failed_machines.remember("ns", _rental(), "x")
    assert k8s.status_patches == []
    assert failed_machines.recent({"failedMachines": [_failed(1, seconds=1)]}) == {}


async def test_retry_for_the_same_rental_writes_once(k8s: FakeK8s) -> None:
    status = _rental(lastLaunchTime=_ago(minutes=5))
    await failed_machines.remember("ns", status, "x")
    await failed_machines.remember("ns", status, "x")
    assert len(k8s.status_patches) == 1
    # A later rental on the same machine that fails too is news.
    await failed_machines.remember("ns", _rental(lastLaunchTime=_ago(seconds=-1)), "y")
    assert [e["reason"] for e in _entries(k8s)] == ["y"]


async def test_concurrent_writer_is_not_overwritten(
    k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = k8s.patch_namespaced_custom_object_status
    conflicts = iter([True, False])

    def racing(**kwargs: Any) -> Any:
        if next(conflicts):
            stored = k8s.objects[("vastorders", "ord")]
            stored["status"]["failedMachines"] = [_failed(9, seconds=1)]
            stored["metadata"]["resourceVersion"] = "50"
        return real(**kwargs)

    monkeypatch.setattr(k8s, "patch_namespaced_custom_object_status", racing)
    await failed_machines.remember("ns", _rental(), "x")
    assert [e["machineId"] for e in _entries(k8s)] == [9, 7]


@pytest.mark.parametrize(
    "error", [ApiException(status=409), ApiException(status=403), ConnectionError("down")]
)
async def test_a_failed_write_never_stops_the_launch(
    k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch, error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(**_: Any) -> None:
        raise error

    monkeypatch.setattr(k8s, "patch_namespaced_custom_object_status", refuse)
    await failed_machines.remember("ns", _rental(), "x")
    assert "not remembered" in caplog.text


async def test_deleted_order_is_ignored(k8s: FakeK8s) -> None:
    k8s.objects.clear()
    await failed_machines.remember("ns", _rental(), "x")


def test_real_api_object_is_used() -> None:
    assert type(failed_machines._custom()).__name__ == "CustomObjectsApi"


# ---------- whose fault ----------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"phase": "Running"}, True),
        ({"phase": "Failed", "message": "Container failed to start: no device"}, True),
        ({"phase": "Stopped"}, True),
        ({"phase": "Stopped", "interruptible": True}, False),
        ({"phase": "Failed", "interruptible": True}, True),
        ({"phase": "Failed", "message": "Instance 5 not found on Vast.ai"}, False),
        ({"phase": "Failed", "message": f"{WRONG_TEMPLATE} abc, not the requested"}, False),
        ({"phase": "Stopped", "rentalEndTime": _ago(minutes=1)}, False),
        ({"phase": "Stopped", "rentalEndTime": _ago(hours=-9)}, True),
    ],
)
def test_machine_at_fault(status: dict[str, Any], expected: bool) -> None:
    assert machine_at_fault(status) is expected


def test_bid_flag_comes_from_vast() -> None:
    assert InstanceState.from_api({"id": 1, "is_bid": True}).is_bid is True
    assert InstanceState.from_api({"id": 1}).is_bid is False


# ---------- ranking ----------


def _published(*machines: int, failed: list[dict[str, Any]]) -> dict[str, Any]:
    offers = [{"id": 100 + m, "machineId": m, "pricePerHour": 0.1} for m in machines]
    return {"matchingOffers": offers, "cheapestOfferId": offers[0]["id"], "failedMachines": failed}


def _candidates(k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> list[int]:
    monkeypatch.setattr(resolver, "_custom", lambda: k8s)
    return [p.offer_id for p in resolver.fetch_order_candidates("ns", "ord", **kwargs)]


def test_failed_machines_last_oldest_failure_first(
    k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    k8s.objects[("vastorders", "ord")]["status"] = _published(
        1, 2, 3, 4, failed=[_failed(1, hours=1), _failed(2, hours=2), _failed(3, hours=25)]
    )
    assert _candidates(k8s, monkeypatch) == [103, 104, 102, 101]
    # An offer to avoid goes behind the good ones, before the failed machines.
    assert _candidates(k8s, monkeypatch, avoid=frozenset({103})) == [104, 103, 102, 101]


def test_pin_on_a_failed_machine_opens_the_pool(
    k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    k8s.objects[("vastorders", "ord")]["status"] = _published(1, 2, failed=[_failed(1, hours=1)])
    assert _candidates(k8s, monkeypatch, offer_id=101) == [102, 101]
    assert _candidates(k8s, monkeypatch, offer_id=102) == [102]


async def test_order_ranks_before_it_cuts(monkeypatch: pytest.MonkeyPatch) -> None:
    offers = [_offer(1, 0.1, "Texas, US"), _offer(2, 0.2, "Texas, US"), _offer(3, 0.3, "Texas, US")]

    class Search:
        async def search_offers(self, filters: Any) -> list[Offer]:
            return offers

    monkeypatch.setattr(order, "_client_for", lambda spec, ns: Search())
    for handler in (order.on_create, order.on_update):
        patch = e2e._Patch()
        await handler(
            spec={"maxResults": 2}, patch=patch, namespace="ns", logger=log,
            status={"failedMachines": [_failed(1, hours=1)]},
        )
        assert [o["id"] for o in patch.status["matchingOffers"]] == [2, 3]
        assert patch.status["cheapestOfferId"] == 2
        assert "failedMachines" not in patch.status, "only failed_machines.py writes the list"


async def test_group_spreads_over_good_machines_first(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCustom()
    cr = _group_order("ord", [101, 102, 103])
    for offer in cr["status"]["matchingOffers"]:
        offer["machineId"] = offer["id"] - 100
    cr["status"]["failedMachines"] = [_failed(1, hours=1)]
    fake.add("vastorders", cr)
    await _run(monkeypatch, fake, replicas=2)
    pins = {c["spec"]["orderRef"]["offerId"] for c in _children(fake).values()}
    assert pins == {102, 103}
    # Soft: the third replica still gets the failed machine.
    await _run(monkeypatch, fake, replicas=3)
    pins = {c["spec"]["orderRef"]["offerId"] for c in _children(fake).values()}
    assert pins == {101, 102, 103}


# ---------- hard exclusion ----------


def test_exclusion_on_real_offers() -> None:
    offers = _offers()
    machine, host = offers[0].machine_id, offers[-1].host_id
    outcome = place_with_fallback(offers, Placement.from_spec(
        {"placement": {"excludeMachines": [machine], "excludeHosts": [host]}}
    ))
    gone = [o for o in offers if o.machine_id == machine or o.host_id == host]
    assert len(outcome.accepted) == len(offers) - len(gone)
    assert outcome.rejected[REJECT_MACHINE] + outcome.rejected[REJECT_HOST] == len(gone)
    assert not {o.id for o in gone} & {p.raw.id for p in outcome.accepted}


def test_exclusion_holds_in_the_fallback_region() -> None:
    offers = [_offer(1, 0.1, "Texas, US", host=5), _offer(2, 0.2, "Texas, US", host=6),
              _offer(3, 0.3, "Texas, US", host=7)]
    outcome = place_with_fallback(offers, Placement.from_spec({"placement": {
        "region": "us-east", "fallbackRegions": ["us-central"],
        "excludeMachines": [1], "excludeHosts": [6],
    }}))
    assert outcome.region_in_use == "us-central"
    assert [p.raw.id for p in outcome.accepted] == [3]


# ---------- a replacement that failed ----------


def _replacement(launched_ago: float) -> dict[str, Any]:
    return _in_flight(launched_ago) | {
        "rolloverMachineId": 8, "rolloverHostId": 80, "rolloverResolvedOrder": "ord@3#55",
    }


async def _finish(
    status: dict[str, Any], green: InstanceState, monkeypatch: pytest.MonkeyPatch
) -> _Client:
    monkeypatch.setattr(instance, "probe", _probe(False))
    client = _Client({1111: _state(1111), 2222: green})
    await instance._maybe_rollover(
        spec=BG_SPEC, status=status, patch=e2e._Patch(), state=_state(1111),  # type: ignore[arg-type]
        client=client, ref=operations.Ref("ns", "inst", "uid-1"), logger=log,  # type: ignore[arg-type]
    )
    return client


@pytest.mark.parametrize("why", ["BlueGreen", "Expiry"])
async def test_timed_out_replacement(
    k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    status = _replacement(700) | {"rolloverReason": why}
    client = await _finish(status, _state(2222, ports={8080: 4}), monkeypatch)
    assert client.destroyed == [2222]
    (entry,) = _entries(k8s)
    assert (entry["machineId"], entry["hostId"]) == (8, 80)
    assert entry["reason"].startswith("replacement: not ready within")


async def test_replacement_that_does_not_start(
    k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = replace(_state(2222), status="created", container_error="no such device")
    await _finish(_replacement(60), broken, monkeypatch)
    assert "no such device" in _entries(k8s)[0]["reason"]


async def test_outbid_replacement_is_not_the_machines_fault(
    k8s: FakeK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await _finish(
        _replacement(700), replace(_state(2222), status="stopped", is_bid=True), monkeypatch
    )
    assert client.destroyed == [2222]
    assert _entries(k8s) == []


# ---------- the controller chain ----------


@pytest.fixture
def chain(world: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(failed_machines, "_custom", resolver._custom)
    return world


def _machines(chain: Any, market: str, **prices: float) -> None:
    for name, price in prices.items():
        number = int(name[1:])
        chain.add_offer(market, 100 + number, price)
        chain.offers[market][-1] = replace(
            chain.offers[market][-1], machine_id=number, host_id=number * 10
        )


def _cr(chain: Any, kind: str, name: str) -> dict[str, Any]:
    return chain.k8s[(kind, name)]


SELF_HEAL = {
    "restartPolicy": "Always", "restartGraceSeconds": 0, "minRestartIntervalSeconds": 0,
}


async def _start(chain: Any, extra: dict[str, Any], rental: dict[str, Any] | None = None) -> None:
    e2e._seed_cr(
        chain,
        {"gpu": {"names": ["RTX_4090"]}, "price": {"maxPerHour": 0.5}, "rental": rental or {}},
        ["InstanceFailed", "InstanceStopped"], extra,
    )
    _cr(chain, "vastalerts", "al")["spec"]["cooldownSeconds"] = 0
    await e2e._tick_order(chain)
    await e2e._create_instance_cr(chain)
    await e2e._tick_instance(chain)
    await e2e._tick_alert(chain)


@pytest.mark.parametrize("healer", ["restartPolicy", "VastAlert"])
async def test_two_bad_machines_then_the_good_one(chain: Any, healer: str) -> None:
    """Without the memory the rental goes back and forth between 1 and 2."""
    _machines(chain, "on-demand", m1=0.10, m2=0.20, m3=0.30)
    await _start(chain, SELF_HEAL if healer == "restartPolicy" else {})
    vi = _cr(chain, "vastinstances", "inst")["status"]
    # The market never changes: Vast.ai lists a machine again once it is free.
    for _ in range(6):
        await e2e._tick_instance(chain)  # the rental runs, then its machine breaks
        await e2e._tick_alert(chain)
        if vi["offerId"] != 103:
            chain.fail_start(vi["instanceId"], "no such device")
        await e2e._tick_instance(chain)
        await e2e._tick_alert(chain)
        await e2e._tick_instance(chain)
        await e2e._tick_order(chain)
    assert [c["offer_id"] for c in chain.create_calls] == [101, 102, 103]
    assert len(chain.instances) == 1, "every bad rental was destroyed"
    entries = _cr(chain, "vastorders", "ord")["status"]["failedMachines"]
    assert [(e["machineId"], e["hostId"]) for e in entries] == [(1, 10), (2, 20)]
    # A second VastInstance on the same Order starts on the good machine.
    assert _cr(chain, "vastorders", "ord")["status"]["cheapestOfferId"] == 103


async def test_only_bad_machine_is_used_again(chain: Any) -> None:
    _machines(chain, "on-demand", m1=0.10)
    await _start(chain, SELF_HEAL)
    vi = _cr(chain, "vastinstances", "inst")["status"]
    chain.fail_start(vi["instanceId"], "no such device")
    await e2e._tick_instance(chain)  # sees the failure
    await e2e._tick_instance(chain)  # the grace period is over
    assert [c["offer_id"] for c in chain.create_calls] == [101, 101]
    assert vi["instanceId"] in chain.instances


@pytest.mark.parametrize("healer", ["restartPolicy", "VastAlert"])
async def test_outbid_rental_does_not_blame_the_machine(chain: Any, healer: str) -> None:
    _machines(chain, "interruptible", m1=0.10, m2=0.20)
    await _start(
        chain, SELF_HEAL if healer == "restartPolicy" else {}, rental={"type": "interruptible"}
    )
    vi = _cr(chain, "vastinstances", "inst")["status"]
    assert vi["interruptible"] is True
    chain.outbid(vi["instanceId"])
    await e2e._tick_instance(chain)
    if healer == "restartPolicy":
        await e2e._tick_instance(chain)  # the grace period is over
    await e2e._tick_alert(chain)
    assert [c["offer_id"] for c in chain.create_calls] == [101, 102]
    assert "failedMachines" not in _cr(chain, "vastorders", "ord")["status"]


async def test_alert_recreate_of_a_group_child_stays_off_its_siblings(
    chain: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _machines(chain, "on-demand", m1=0.10, m2=0.20, m3=0.30, m4=0.40)
    sibling = {
        "metadata": {"name": "grp-1"},
        "spec": {"orderRef": {"name": "ord", "offerId": 102}},
        "status": {"instanceId": 5, "offerId": 102, "hostId": 30},
    }
    monkeypatch.setattr(surge, "_list_siblings", lambda ns, group: [sibling])
    await _start(chain, {
        "orderRef": {"name": "ord", "offerId": 101},
        "surge": {"group": "grp", "maxSurge": 1, "spreadBy": ["hostId"]},
    })
    chain.fail_start(_cr(chain, "vastinstances", "inst")["status"]["instanceId"], "no device")
    await e2e._tick_instance(chain)
    await e2e._tick_alert(chain)
    # Not the failed 101, the sibling's offer 102, nor 103 on the sibling's host.
    assert [c["offer_id"] for c in chain.create_calls] == [101, 104]


async def test_vanished_rental_does_not_blame_the_machine(chain: Any) -> None:
    _machines(chain, "on-demand", m1=0.10, m2=0.20)
    await _start(chain, SELF_HEAL)
    chain.reclaim(_cr(chain, "vastinstances", "inst")["status"]["instanceId"])
    await e2e._tick_instance(chain)
    assert len(chain.create_calls) == 2
    assert "failedMachines" not in _cr(chain, "vastorders", "ord")["status"]


async def test_template_change_does_not_blame_the_machine(chain: Any) -> None:
    _machines(chain, "on-demand", m1=0.10, m2=0.20)
    await _start(chain, {"recreateOnTemplateUpdate": True})
    template = _cr(chain, "vasttemplates", "tmpl")
    template["metadata"]["generation"] = 2
    template["status"]["vastTemplateHash"] = "hash-2"
    await e2e._tick_instance(chain)
    assert len(chain.create_calls) == 2
    assert "failedMachines" not in _cr(chain, "vastorders", "ord")["status"]


# ---------- the knob ----------


def test_config_reads_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VAST_FAILED_MACHINE_SECONDS", raising=False)
    assert config.OperatorConfig.from_env().failed_machine_seconds == 86400
    monkeypatch.setenv("VAST_FAILED_MACHINE_SECONDS", "0")
    assert config.OperatorConfig.from_env().failed_machine_seconds == 0


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
@pytest.mark.parametrize(("args", "value"), [
    ((), "86400"), (("--set", "config.failedMachineSeconds=0"), "0"),
])
def test_chart_passes_the_knob(args: tuple[str, ...], value: str) -> None:
    chart = Path(__file__).resolve().parents[1] / "deploy/helm/vastai-operator"
    out = subprocess.run(
        ["helm", "template", "op", str(chart), "-s", "templates/deployment.yaml", *args],
        capture_output=True, text=True, check=True,
    ).stdout
    assert f'name: VAST_FAILED_MACHINE_SECONDS\n              value: "{value}"' in out

"""Cost of rentals, and credit and spend of the account, as Prometheus sees them."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from tests.test_prometheus_rules import _rules
from tests.test_rollover import _Client, _pending_status, _state
from tests.test_wire_fakevast import fake  # noqa: F401 - fixture: the real SDK against fakevast
from vastai_operator import account, metrics, operations, vast_client
from vastai_operator.config import OperatorConfig
from vastai_operator.handlers import instance
from vastai_operator.spend import hourly_cost
from vastai_operator.vast_client import InstanceState, VastAPIError, VastClient


class _Patch:
    def __init__(self) -> None:
        self.status: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vast_client, "_inventory", {})
    monkeypatch.setattr(account, "_state", account._State())


@pytest.fixture
def scrape() -> Iterator[Any]:
    servers = []

    def _scrape(*statuses: dict[str, Any], leader: bool = True, **kw: Any) -> dict[str, float]:
        items = [{"metadata": {"namespace": "prod", "name": f"i{n}"}, "status": s}
                 for n, s in enumerate(statuses)]
        server = metrics.serve(0, is_leader=lambda: leader,
                               list_instances=kw.get("list_instances", lambda: items))
        servers.append(server)
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/metrics") as resp:
            lines = resp.read().decode().splitlines()
        pairs = [line.rsplit(" ", 1) for line in lines if not line.startswith("#")]
        return {k: float(v) for k, v in pairs if "_cost_" in k or "_account_" in k}

    yield _scrape
    for server in servers:
        server.shutdown()
        server.server_close()


# ---------- cost of a rental ----------


def test_hourly_cost() -> None:
    rows = [
        {"dph_total": 0.7, "storage_total_cost": 0.1, "cur_state": "running"},
        {"dph_total": 0.7, "storage_total_cost": 0.1, "intended_status": "stopped"},
        {"dph_total": 0.7, "storage_total_cost": 0.1, "cur_state": "stopped"},
        {"dph_total": 0.5, "cur_state": "stopped"},  # storage price unknown
        {"dph_total": None},
    ]
    assert hourly_cost(rows) == pytest.approx(0.7 + 0.1 + 0.1 + 0.5)
    assert hourly_cost([]) == 0.0


def test_a_stopped_rental_costs_its_storage_in_status_too() -> None:
    raw = {"id": 1, "dph_total": 0.7, "storage_total_cost": 0.1, "intended_status": "stopped"}
    assert InstanceState.from_api(raw).dph_total == 0.1


def _cost(name: str, rental: str = "current") -> str:
    return ("vastop_instance_cost_dollars_per_hour"
            f'{{namespace="prod",rental="{rental}",vastinstance="{name}"}}')


def test_only_existing_rentals_have_a_cost(scrape: Any) -> None:
    price = {"actualCostPerHour": 0.4}
    assert scrape(
        {"instanceId": 1, "phase": "Running", **price},
        {"instanceId": 2, "rolloverInstanceId": 3, "rolloverCostPerHour": 0.5, **price},
        {"observedInstanceId": 4, **price},
        {"instanceId": 5, "phase": "Failed", "message": "Container failed to start", **price},
        # No rental: lost, destroyed before a relaunch, price not read yet.
        {"instanceId": 6, "phase": "Failed", "message": "Instance 6 not found on Vast.ai", **price},
        {"instanceId": None, "phase": "Resolving", **price},
        {"instanceId": 7, "rolloverInstanceId": 8},
    ) == {
        _cost("i0"): 0.4, _cost("i1"): 0.4, _cost("i1", "replacement"): 0.5,
        _cost("i2"): 0.4, _cost("i3"): 0.4,
    }


@pytest.mark.parametrize("healthy", [False, True])
async def test_cost_of_a_replacement_moves_with_it(
    monkeypatch: pytest.MonkeyPatch, healthy: bool
) -> None:
    async def _probe(url: str, *, timeout_seconds: float = 5.0) -> tuple[bool, str]:
        return healthy, "HTTP"

    monkeypatch.setattr(instance, "probe", _probe)
    patch = _Patch()
    new = replace(_state(iid=2222, ports={8080: 41000}), dph_total=0.6)
    await instance._finish_rollover(
        {"healthCheck": {"port": 8080}, "rollover": {}}, _pending_status(), patch,
        instance.RolloverConfig(), _Client({1111: _state(iid=1111), 2222: new}),
        operations.Ref("ns", "inst", "uid-1"), instance._log,
    )
    if healthy:
        assert patch.status["actualCostPerHour"] == 0.6
        assert patch.status["rolloverCostPerHour"] is None
    else:
        assert "actualCostPerHour" not in patch.status
        assert patch.status["rolloverCostPerHour"] == 0.6


# ---------- account, over the wire ----------


async def _rent(world: Any) -> None:
    for offer in (1, 2):  # 0.2 and 0.3 dollars; nobody's VastInstance owns them
        assert world.create_instance(offer, {})[0] == 200


async def test_account_metrics(fake: Any, scrape: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("VAST_API_KEY", "own-key")
    await _rent(fake)
    fake.account |= {"credit": 12.5, "has_billing": True, "autobill_threshold": 10}
    before = time.time()
    account.start()
    try:
        while account.current() is None:
            await asyncio.sleep(0.01)
        found = scrape()
        assert found.pop("vastop_account_last_success_timestamp_seconds") >= before
        assert found == {  # and no label: neither user, email nor key
            "vastop_account_credit_dollars": 12.5,
            "vastop_account_spend_dollars_per_hour": pytest.approx(0.5),
            "vastop_account_autobilling_threshold_dollars": 10.0,
        }
        calls = len(fake.calls)
        scrape()
        assert len(fake.calls) == calls  # a scrape does not reach Vast.ai
        assert scrape(leader=False) == {}
    finally:
        account.stop()
    assert scrape() == {}


async def test_polls_again_after_the_interval(
    fake: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setenv("VAST_API_KEY", "own-key")
    monkeypatch.setattr(account, "CONFIG", replace(account.CONFIG, account_poll_seconds=0.01))
    fake.faults.account_status = [403]  # one failure does not end the polling
    account.start()
    try:
        while account.current() is None:
            await asyncio.sleep(0.01)
    finally:
        account.stop()


def test_no_own_key_no_account_metrics(scrape: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VAST_API_KEY", raising=False)
    account.start()
    assert scrape() == {}


async def test_vast_failure_keeps_the_scrape_and_shows_the_age(
    fake: Any, scrape: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    monkeypatch.setattr(account, "polling", lambda: True)
    client = VastClient("own-key")
    fake.faults.account_status = [403]
    await account.poll(client)
    age = "vastop_account_last_success_timestamp_seconds"
    running = {"instanceId": 1, "actualCostPerHour": 0.4}
    assert scrape(running) == {_cost("i0"): 0.4, age: 0.0}

    await account.poll(client)
    read_at = account.last_success()
    assert read_at > 0
    fake.faults.account_status = [403]
    await account.poll(client)
    assert account.last_success() == read_at
    assert "vastop_account_credit_dollars" in scrape()  # one miss is no gap

    monkeypatch.setattr(account.time, "time", lambda: read_at + account.MAX_AGE_SECONDS + 1)
    assert scrape(running) == {_cost("i0"): 0.4, age: pytest.approx(read_at)}
    assert "HTTPError" in caplog.text
    assert "own-key" not in caplog.text and "owner@example.com" not in caplog.text


async def test_an_answer_without_credit_is_not_zero_credit(
    fake: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    del fake.account["credit"]
    with pytest.raises(VastAPIError, match="KeyError") as failure:
        await VastClient("k").show_account()
    assert failure.value.__cause__ is None
    await account.poll(VastClient("k"))
    assert account.current() is None


async def test_an_unexpected_listing_does_not_end_the_polling(
    fake: Any, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    await _rent(fake)
    next(iter(fake.instances.values()))["dph_total"] = "private text"
    await account.poll(VastClient("k"))
    assert account.current() is None
    assert "ValueError" in caplog.text and "private text" not in caplog.text


@pytest.mark.parametrize("operation", ["show_user", "show_instances"])
async def test_a_failed_read_leaks_nothing(
    fake: Any, operation: str, scrape: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str],
    kube_events: list[dict[str, Any]],
) -> None:
    """Neither the reply nor the URL of a failed request leaves poll()."""
    response = requests.Response()
    response.status_code = 403
    response.url = "https://api.example.com/x/?api_key=own-key"
    response._content = b'{"email": "owner@example.com", "fullname": "Jane Roe"}'

    def refused(**_: Any) -> None:
        raise requests.HTTPError(
            f"403 for url: {response.url} own-key {response.text}", response=response)

    client = VastClient("own-key")
    monkeypatch.setattr(client, "_sdk", SimpleNamespace(
        show_user=lambda: {"credit": 5}, show_instances=lambda: []))
    setattr(client._sdk, operation, refused)
    monkeypatch.setattr(account, "polling", lambda: True)
    caplog.set_level("DEBUG")
    await account.poll(client)

    (record,) = [r for r in caplog.records if r.name == account.logger.name]
    assert record.getMessage() == (
        f"Cannot read the Vast.ai account: {operation} failed with HTTPError, HTTP status 403")
    assert record.exc_info is None
    found = scrape()
    assert found == {"vastop_account_last_success_timestamp_seconds": 0.0}
    assert kube_events == []
    everything = caplog.text + "".join(capfd.readouterr()) + str(found) + repr(record.args)
    for private in ("own-key", "owner@example.com", "Jane Roe", "api.example.com"):
        assert private not in everything


@pytest.mark.parametrize(
    ("fields", "threshold"),
    [
        ({"has_billing": True, "autobill_threshold": 50}, 50),
        ({"has_billing": True, "autobill_threshold": None}, 0),
        ({"has_billing": False, "autobill_threshold": 50}, 0),
        ({"has_billing": True, "billing_failed": True, "autobill_threshold": 50}, 0),
    ],
)
async def test_autobilling_threshold(
    fake: Any, fields: dict[str, Any], threshold: float  # noqa: F811
) -> None:
    fake.account |= fields
    assert (await VastClient("k").show_account()).autobilling_threshold == threshold


async def test_fakevast_admin_sets_the_account(fake: Any) -> None:  # noqa: F811
    client = VastClient("k")
    url = str(client._sdk.client.server_url)
    request = urllib.request.Request(
        f"{url}/_admin/account/", data=b'{"credit": 3}', method="POST")
    with urllib.request.urlopen(request) as answer:
        assert json.load(answer) == {"ok": True}
    assert (await client.show_account()).credit == 3


def test_poll_interval_must_be_positive() -> None:
    with pytest.raises(ValueError, match="VAST_ACCOUNT_POLL_INTERVAL"):
        OperatorConfig(account_poll_seconds=0)


# ---------- alerts ----------


@pytest.mark.skipif(
    not (shutil.which("helm") and shutil.which("promtool")), reason="helm or promtool missing")
def test_credit_alerts(tmp_path: Any) -> None:
    rules = [{k: v for k, v in r.items() if k != "annotations"}
             for r in _rules(creditWarningHours=40) if r["alert"].startswith("VastCredit")]
    assert len(rules) == 3
    (tmp_path / "rules.json").write_text(json.dumps({"groups": [{"name": "v", "rules": rules}]}))

    def series(**values: str) -> list[dict[str, str]]:
        job = '{job="sys/vastop-vastai-operator",pod="a"}'
        return [{"series": f"vastop_account_{k}{job}", "values": v} for k, v in values.items()]

    def expect(alert: str, minutes: dict[int, bool]) -> list[dict[str, Any]]:
        severity = "critical" if alert == "VastCreditCritical" else "warning"
        labels = {"severity": severity, "namespace": "sys"}
        return [{"eval_time": f"{m}m", "alertname": alert,
                 "exp_alerts": [{"exp_labels": labels}] if firing else []}
                for m, firing in minutes.items()]

    def case(alert: str, minutes: dict[int, bool], **values: str) -> dict[str, Any]:
        return {"interval": "1m", "input_series": series(**values),
                "alert_rule_test": expect(alert, minutes)}

    credit, spend = "credit_dollars", "spend_dollars_per_hour"
    limit, read = "autobilling_threshold_dollars", "last_success_timestamp_seconds"
    low, critical = "VastCreditLow", "VastCreditCritical"
    tests = [
        # 39 hours left, below the configured 40; topped up after an hour.
        case(low, {20: False, 40: True, 70: False},
             **{credit: "78x60 500x60", spend: "2x120", limit: "0x120"}),
        case(critical, {40: False}, **{credit: "78x60", spend: "2x60", limit: "0x60"}),
        case(critical, {40: True}, **{credit: "10x60", spend: "2x60", limit: "0x60"}),
        # Used up: the stopped rentals still pay for storage.
        case(critical, {40: True}, **{credit: "-1x60", spend: "0.01x60", limit: "0x60"}),
        # Nothing is spent.
        case(low, {60: False}, **{credit: "-1x60", spend: "0x60", limit: "0x60"}),
        case(low, {60: False}, **{credit: "0x60", spend: "0x60", limit: "0x60"}),
        # Autobilling refills at 30 dollars; at minute 60 the card is not charged.
        case(low, {59: False, 80: False, 100: True},
             **{credit: "31x59 29x60", spend: "2x120", limit: "30x120"}),
        case("VastCreditUnreadable", {50: False, 70: True, 91: False},
             **{read: "60x89 5400x30"}),
        # Never read since the start, long after the epoch.
        case("VastCreditUnreadable", {46: False, 65: True}, **{read: "0x120"}),
        # No key of its own, or an older operator.
        {"interval": "1m", "input_series": [], "alert_rule_test": [
            *expect(low, {60: False}), *expect("VastCreditUnreadable", {90: False})]},
    ]
    (tmp_path / "test.json").write_text(json.dumps(
        {"rule_files": ["rules.json"], "evaluation_interval": "1m", "tests": tests}))
    proc = subprocess.run(
        ["promtool", "test", "rules", "test.json"], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr

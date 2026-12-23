"""Tunnel controller against a fake Cloudflare over real HTTP.

``World`` holds one launch record and its VastTunnel, as the operator makes them.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import pytest
from kubernetes.client import ApiException

from tests.fake_k8s import FakeK8s
from tests.fakecloudflare import SECRET, TOKEN, FakeCloudflare
from vastai_operator.cloudflare import api, tunnels
from vastai_operator.cloudflare.api import CloudflareApi, CloudflareError
from vastai_operator.cloudflare.routes import tunnel_spec
from vastai_operator.cloudflare.settings import CloudflareSettings
from vastai_operator.cloudflare.tunnels import FINALIZER, CleanupPendingError, Tunnels
from vastai_operator.config import CONFIG, OperatorConfig
from vastai_operator.leadership import NotLeaderError
from vastai_operator.release_policy import ReleasePolicy

ACCOUNT, ZONE_ID, ZONE = "a" * 32, "b" * 32, "example.com"
SETTINGS = {
    "accountId": ACCOUNT, "zoneId": ZONE_ID, "zone": ZONE, "roles": {"media-5090": {"port": 8000}},
}


def _ago(seconds: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=seconds)).isoformat()


class ClusterK8s(FakeK8s):
    def list_cluster_custom_object(self, *, plural: str, **_: Any) -> dict[str, Any]:
        return {"items": [o for (kind, _), o in self.objects.items() if kind == plural]}


class World:
    def __init__(self, base_url: str, cloudflare: FakeCloudflare) -> None:
        self.cf = cloudflare
        self.k8s = ClusterK8s()
        self.allowed = True
        self.now = 1000.0
        self.api = CloudflareApi(TOKEN, base_url, self._guard, clock=lambda: self.now)
        config = replace(CONFIG, cloudflare=CloudflareSettings.from_json(json.dumps(SETTINGS)))
        self.tunnels = Tunnels(self.k8s, self.api, config)

    def _guard(self) -> None:
        if not self.allowed:
            raise NotLeaderError("standby")

    def launch(self, name: str = "launch1", rental: int = 7) -> dict[str, Any]:
        route = str(uuid.uuid4())
        record = self.k8s.add("vastenrollments", name, spec={
            "instance": {"namespace": "prod", "name": "gpu", "uid": "uid-gpu"},
            "generation": rental, "role": "media-5090", "rentalId": rental,
            "route": {"id": route, "hostname": f"gpu-{route}.{ZONE}"},
        })
        return self.k8s.add(
            "vasttunnels", name, spec=tunnel_spec(record),
            metadata={"namespace": "prod", "finalizers": [FINALIZER]},
        )

    def tick(self, name: str = "launch1") -> dict[str, Any]:
        """One timer tick, long enough after the last one to check again."""
        obj = self.k8s.objects[("vasttunnels", name)]
        if "lastCheckTime" in obj["status"]:
            obj["status"]["lastCheckTime"] = _ago(3600)
        self.tunnels.reconcile("prod", name, f"uid-{name}")
        status: dict[str, Any] = obj["status"]
        return status

    def settle(self, name: str = "launch1") -> None:
        """Let the wait for a create without an answer pass."""
        self.k8s.objects[("vasttunnels", name)]["status"]["createRequestedAt"] = _ago(3600)

    def delete(self, name: str = "launch1") -> None:
        self.tunnels.cleanup("prod", name, f"uid-{name}")

    def reason(self, name: str = "launch1") -> str:
        status = self.k8s.objects[("vasttunnels", name)]["status"]
        return str(tunnels.condition(status, "Provisioned")["reason"])

    @property
    def record(self) -> dict[str, Any]:
        (record,) = self.cf.records.values()
        return record


@pytest.fixture
def world() -> Iterator[World]:
    fake = FakeCloudflare()
    server = fake.serve()
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield World(f"http://127.0.0.1:{server.server_address[1]}", fake)
    server.shutdown()
    server.server_close()


# ---------- provisioning ----------


def test_provisions_tunnel_ingress_and_dns(world: World) -> None:
    host = world.launch()["spec"]["route"]["hostname"]
    status = world.tick()
    (tunnel,) = world.cf.live()
    assert tunnel["name"] == host.removesuffix(f".{ZONE}")
    assert [
        {k: v for k, v in rule.items() if v} for rule in world.cf.ingress[tunnel["id"]]
    ] == [{"hostname": host, "service": "http://127.0.0.1:8000"}, {"service": "http_status:404"}]
    assert world.record == {
        "id": status["dnsRecordId"], "name": host, "type": "CNAME", "proxied": True, "ttl": 1,
        "content": f"{tunnel['id']}.cfargotunnel.com", "comment": "vastop uid-launch1",
    }
    assert (status["phase"], status["tunnelId"]) == ("Provisioned", tunnel["id"])
    assert (status["accountId"], status["zoneId"]) == (ACCOUNT, ZONE_ID)
    assert "createRequestedAt" not in status


def test_connected_follows_cloudflare(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.live()[0]["status"] = "healthy"
    status = world.tick()
    since = tunnels.condition(status, "Connected")["lastTransitionTime"]
    assert status["phase"] == "Connected"
    assert tunnels.condition(world.tick(), "Connected")["lastTransitionTime"] == since
    world.cf.live()[0]["status"] = "down"
    assert world.tick()["phase"] == "Provisioned"


def test_repeated_ticks_write_nothing(world: World) -> None:
    world.launch()
    for _ in range(4):
        world.tick()
    assert world.cf.count("(POST|PUT|PATCH|DELETE)") == 3


def test_a_recent_check_is_not_repeated(world: World) -> None:
    world.launch()
    world.tick()
    calls = len(world.cf.calls)
    world.tunnels.reconcile("prod", "launch1", "uid-launch1")
    assert len(world.cf.calls) == calls


def test_simultaneous_reconciles_make_one_tunnel(world: World) -> None:
    world.launch()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: world.tunnels.reconcile("prod", "launch1", "uid-launch1"), range(4)))
    assert (world.cf.count("POST"), len(world.cf.live())) == (2, 1)


def test_blue_and_green_do_not_share_anything(world: World) -> None:
    world.launch("blue", 7)
    world.launch("green", 8)
    blue, green = world.tick("blue"), world.tick("green")
    assert blue["tunnelId"] != green["tunnelId"]
    assert blue["dnsRecordId"] != green["dnsRecordId"]
    world.delete("blue")
    assert [t["id"] for t in world.cf.live()] == [green["tunnelId"]]
    assert world.record["id"] == green["dnsRecordId"]
    assert world.tick("green")["phase"] == "Provisioned"


@pytest.mark.parametrize("path", ["cfd_tunnel$", "dns_records$"])
def test_lost_answer_is_looked_up_not_repeated(world: World, path: str) -> None:
    world.launch()
    world.cf.fail("POST", path, lost=True)
    assert world.tick()["phase"] == "Pending"
    assert world.reason() == "CloudflareError"
    assert world.tick()["phase"] == "Provisioned"
    assert (world.cf.count("POST"), len(world.cf.live()), len(world.cf.records)) == (2, 1, 1)


def test_failed_create_is_repeated_only_after_a_wait(world: World) -> None:
    world.launch()
    world.cf.fail("POST", "cfd_tunnel$", status=502)
    world.tick()
    world.tick()
    assert world.cf.count("POST") == 1, "the first create may still show up"
    world.settle()
    assert world.tick()["phase"] == "Provisioned"


def test_crash_after_the_create_is_healed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.launch()
    real = world.tunnels._set_status

    def _crash(obj: Any, fields: dict[str, Any]) -> None:
        if fields.get("tunnelId"):
            raise SystemExit
        real(obj, fields)

    monkeypatch.setattr(world.tunnels, "_set_status", _crash)
    with pytest.raises(SystemExit):
        world.tick()
    monkeypatch.undo()
    assert world.tick()["phase"] == "Provisioned"
    assert len(world.cf.live()) == 1


def test_stale_dns_and_ingress_are_corrected(world: World) -> None:
    world.launch()
    status = world.tick()
    world.record.update(content=f"{uuid.uuid4()}.cfargotunnel.com", proxied=False)
    world.cf.ingress[status["tunnelId"]] = [{"service": "http://127.0.0.1:22"}]
    world.tick()
    assert world.record["content"] == f"{status['tunnelId']}.cfargotunnel.com"
    assert world.record["proxied"] is True
    assert world.cf.ingress[status["tunnelId"]][0]["service"] == "http://127.0.0.1:8000"
    assert world.cf.count("POST") == 2


def test_ingress_that_does_not_stick_is_not_provisioned(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.launch()
    monkeypatch.setattr(world.api, "set_ingress", lambda *_: None)
    assert world.tick()["phase"] == "Pending"
    assert not world.cf.records, "no name for a tunnel without its ingress"


@pytest.mark.parametrize("own", [False, True])
def test_unexpected_dns_records_are_not_touched(world: World, own: bool) -> None:
    host = world.launch()["spec"]["route"]["hostname"]
    comment = "vastop uid-launch1" if own else "somebody"
    records = [world.cf.add_record(name=host, type="A", content=f"192.0.2.{i}", comment=comment)
               for i in range(2)]
    before = [dict(r) for r in records]
    assert world.tick()["phase"] == "Failed"
    assert world.reason() == "DnsConflict"
    assert list(world.cf.records.values()) == before


def test_deleted_tunnel_is_never_made_again(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.live()[0]["deleted_at"] = "now"
    assert world.tick()["phase"] == "Failed"
    world.tick()
    assert world.reason() == "TunnelDeleted"
    assert world.cf.count("POST .*cfd_tunnel$") == 1


def test_renamed_and_ambiguous_tunnels_need_a_person(world: World) -> None:
    world.launch("one")
    world.tick("one")
    world.cf.live()[0]["name"] = "renamed"
    world.tick("one")
    assert world.reason("one") == "TunnelRenamed"
    name = world.launch("two")["spec"]["route"]["hostname"].split(".")[0]
    world.cf.add_tunnel(name)
    world.cf.add_tunnel(name)
    world.tick("two")
    assert world.reason("two") == "Ambiguous"


def test_api_outage_does_not_take_a_working_route_down(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.fail("GET", "cfd_tunnel", status=500)
    assert world.tick()["phase"] == "Provisioned"


def test_rate_limit_stops_all_calls_until_it_ends(world: World) -> None:
    world.launch()
    world.cf.fail("GET", "cfd_tunnel", status=429, headers={"Retry-After": "120"})
    world.tick()
    calls = len(world.cf.calls)
    world.tick()
    assert len(world.cf.calls) == calls
    world.now += 121
    assert world.tick()["phase"] == "Provisioned"


@pytest.mark.parametrize("header, seconds", [
    ({}, 300), ({"Retry-After": "soon"}, 300), ({"Retry-After": "9999"}, 300),
    ({"Retry-After": "0"}, 1),
])
def test_retry_after_is_bounded(world: World, header: dict[str, str], seconds: float) -> None:
    world.cf.fail("GET", "cfd_tunnel", status=429, headers=header)
    with pytest.raises(CloudflareError) as caught:
        world.api.list_tunnels(ACCOUNT)
    assert caught.value.retry_after == seconds


# ---------- who may have a route ----------


@pytest.mark.parametrize("change", [
    {"rentalId": 8}, {"rentalId": None}, {"revokedAt": "now"}, {"generation": 9},
    {"role": "other"}, {"route": None}, {"route": {"hostname": f"www.{ZONE}"}},
    {"instance": {"uid": "other"}}, {"instance": {"namespace": "other"}},
])
def test_registry_overrules_the_tunnel_object(world: World, change: dict[str, Any]) -> None:
    world.launch()
    world.k8s.patch_namespaced_custom_object(
        group="", version="", namespace="", plural="vastenrollments", name="launch1",
        body={"spec": change},
    )
    assert world.tick()["phase"] == "Failed"
    assert world.reason() == "NotRegistered"
    assert not world.cf.calls


def test_handmade_tunnel_does_nothing(world: World) -> None:
    world.launch()
    del world.k8s.objects[("vastenrollments", "launch1")]
    world.tick()
    assert world.reason() == "NotRegistered"
    world.delete()
    assert not world.cf.calls


def test_registry_outage_is_not_a_refusal(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.launch()
    real = world.k8s.get_namespaced_custom_object

    def _down(**kwargs: Any) -> Any:
        if kwargs["plural"] == "vastenrollments":
            raise ApiException(status=500)
        return real(**kwargs)

    monkeypatch.setattr(world.k8s, "get_namespaced_custom_object", _down)
    with pytest.raises(ApiException):
        world.tick()
    assert "phase" not in world.k8s.objects[("vasttunnels", "launch1")]["status"]


@pytest.mark.parametrize("change, reason", [
    ({"roles": {"other": {"port": 1}}}, "RoleNotAllowed"), ({"zone": "example.org"}, "ZoneChanged"),
])
def test_changed_settings_are_not_applied_to_old_routes(
    world: World, change: dict[str, Any], reason: str
) -> None:
    world.launch()
    settings = CloudflareSettings.from_json(json.dumps(SETTINGS | change))
    world.tunnels = Tunnels(world.k8s, world.api, replace(CONFIG, cloudflare=settings))
    world.tick()
    assert world.reason() == reason
    assert not world.cf.calls


@pytest.mark.parametrize("meta", [
    {"uid": "newer"}, {"deletionTimestamp": "now"}, {"finalizers": []},
])
def test_nothing_is_made_for_an_object_on_its_way_out(world: World, meta: dict[str, Any]) -> None:
    world.launch()["metadata"].update(meta)
    world.tick()
    assert not world.cf.calls


def test_standby_changes_nothing(world: World) -> None:
    world.launch()
    world.allowed = False
    with pytest.raises(NotLeaderError):
        world.tick()
    assert world.cf.count("(POST|PUT|PATCH|DELETE)") == 0


# ---------- cleanup ----------


def test_cleanup_removes_only_its_own(world: World) -> None:
    host = world.launch()["spec"]["route"]["hostname"]
    status = world.tick()
    world.cf.live()[0]["status"] = "healthy"
    other = world.cf.add_tunnel("production")
    foreign = world.cf.add_record(name=host, type="TXT", content="x", comment="somebody")
    world.cf.add_record(name=f"www.{ZONE}", type="CNAME", content="origin.example.net")
    world.delete()
    assert [t["id"] for t in world.cf.live()] == [other["id"]]
    assert foreign["id"] in world.cf.records
    assert status["dnsRecordId"] not in world.cf.records
    assert len(world.cf.records) == 2
    assert status["phase"] == "Revoking"


@pytest.mark.parametrize("path", ["dns_records/", "connections$", "cfd_tunnel/[^/]*$"])
def test_partial_cleanup_is_finished_later(world: World, path: str) -> None:
    world.launch()
    world.tick()
    world.cf.fail("DELETE", path, status=500)
    with pytest.raises(CleanupPendingError, match="HTTP 500"):
        world.delete()
    world.delete()
    assert (world.cf.live(), world.cf.records) == ([], {})
    world.delete()  # and once more is harmless


def test_cleanup_finds_what_the_status_does_not_know(world: World) -> None:
    world.launch()
    world.cf.fail("POST", "cfd_tunnel$", lost=True)
    world.tick()
    assert "tunnelId" not in world.k8s.objects[("vasttunnels", "launch1")]["status"]
    with pytest.raises(CleanupPendingError, match="may still show up"):
        world.delete()
    assert not world.cf.live()
    world.settle()
    world.delete()


def test_cleanup_waits_for_a_late_create(world: World) -> None:
    host = world.launch()["spec"]["route"]["hostname"]
    world.cf.fail("POST", "cfd_tunnel$", status=504)
    world.tick()
    with pytest.raises(CleanupPendingError):
        world.delete()
    world.cf.add_tunnel(host.split(".")[0])
    world.settle()
    world.delete()
    assert not world.cf.live()


def test_reconnecting_connector_delays_the_deletion(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.live()[0].update(status="healthy", reconnects=True)
    with pytest.raises(CleanupPendingError, match="code 1022"):
        world.delete()
    assert not world.cf.records, "the name is gone although the tunnel is not"


def test_renamed_tunnel_is_left_for_a_person(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.live()[0]["name"] = "renamed"
    with pytest.raises(CleanupPendingError, match="by hand") as caught:
        world.delete()
    assert caught.value.delay == 300
    assert len(world.cf.live()) == 1


def test_tunnel_deleted_by_hand_still_loses_its_dns(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.live()[0]["deleted_at"] = "now"
    world.delete()
    assert not world.cf.records


def test_cleanup_waits_out_the_rate_limit(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.fail("GET", "cfd_tunnel", status=429, headers={"Retry-After": "77"})
    with pytest.raises(CleanupPendingError) as caught:
        world.delete()
    assert caught.value.delay == 77


def test_cleanup_of_a_vanished_object(world: World) -> None:
    world.delete("gone")
    assert not world.cf.calls


# ---------- orphans ----------


def test_orphans_are_reported_and_kept(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.live()[0]["created_at"] = _ago(3600)
    orphan = world.cf.add_tunnel(f"gpu-{uuid.uuid4()}")
    world.cf.add_tunnel(f"gpu-{uuid.uuid4()}", created_at=_ago(5))
    world.cf.add_tunnel(f"gpu-{uuid.uuid4()}", created_at=None)
    world.cf.add_tunnel("production")
    assert world.tunnels.orphans() == [orphan["name"]]
    assert world.cf.count("DELETE") == 0


def test_all_pages_are_read(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "PAGE_SIZE", 2)
    for i in range(5):
        world.cf.add_tunnel(f"t{i}")
    assert len(world.api.list_tunnels(ACCOUNT)) == 5
    monkeypatch.setattr(api, "MAX_PAGES", 2)
    with pytest.raises(CloudflareError, match="too many"):
        world.api.list_tunnels(ACCOUNT)


# ---------- secrets and odd answers ----------


def test_no_secret_in_status_or_logs(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    world.launch()
    for method, path in (("POST", "cfd_tunnel$"), ("PUT", "config"), ("POST", "dns_records$")):
        world.cf.fail(method, path, status=400)
        world.tick()
        world.settle()
    world.tick()
    with pytest.raises(CleanupPendingError) as caught:
        world.cf.fail("DELETE", "connections", status=500)
        world.delete()
    kept = repr(world.k8s.objects) + repr(world.k8s.status_patches) + caplog.text + str(caught.value)
    assert "HTTP 400, code 10000" in kept
    assert SECRET not in kept
    assert TOKEN not in kept


@pytest.mark.parametrize("answer, message", [
    ((200, b"<html>"), "HTTP 200"), ((502, b"<html>"), "HTTP 502"),
    ((200, {"success": False, "errors": [{"code": 7}, "x"]}), "code 7"),
    ((200, {"success": True, "result": {"id": "no-uuid", "name": "x"}}), "unexpected answer"),
    ((200, {"success": True, "result": []}), "unexpected answer"),
])
def test_odd_answers_are_errors(
    world: World, monkeypatch: pytest.MonkeyPatch, answer: Any, message: str
) -> None:
    monkeypatch.setattr(world.cf, "answer", lambda *_: answer)
    with pytest.raises(CloudflareError, match=message):
        world.api.create_tunnel(ACCOUNT, "x")


def test_missing_ingress_reads_as_empty(world: World) -> None:
    assert world.api.ingress(ACCOUNT, str(uuid.uuid4())) == []


# ---------- settings ----------


@pytest.mark.parametrize("change", [
    {"accountId": "x"}, {"zoneId": None}, {"zone": "Example.com"}, {"zone": "com"},
    {"zone": f"{'a.' * 95}com"}, {"roles": {}}, {"roles": []}, {"roles": {"r": 1}},
    {"roles": {"r": {"port": 0}}}, {"roles": {"r": {"port": True}}},
    {"roles": {"r": {"port": 80, "host": "x"}}}, {"extra": 1},
])
def test_bad_settings_stop_the_start(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="cloudflare"):
        CloudflareSettings.from_json(json.dumps(SETTINGS | change))


def test_a_public_role_needs_enrollment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAST_CLOUDFLARE", json.dumps(SETTINGS))
    config = OperatorConfig.from_env()
    assert config.cloudflare is not None and config.cloudflare.ports == {"media-5090": 8000}
    policy = ReleasePolicy.from_json(json.dumps(
        {"creatorIds": {"default": 1}, "roles": {"media-5090": {"images": ["i"]}}}))
    with pytest.raises(ValueError, match="needs enrollment"):
        replace(config, release_policy=policy)


def test_controller_needs_settings(world: World) -> None:
    with pytest.raises(ValueError, match="VAST_CLOUDFLARE"):
        Tunnels(world.k8s, world.api, replace(CONFIG, cloudflare=None))


# ---------- things that are already gone, or cannot be read ----------


def test_tunnel_unknown_to_cloudflare_is_never_made_again(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.tunnels.clear()
    assert world.tick()["phase"] == "Failed"
    assert world.reason() == "TunnelDeleted"
    assert not world.cf.live()


def test_dns_record_removed_by_somebody_else_meanwhile(world: World) -> None:
    world.launch()
    world.tick()
    world.cf.fail("DELETE", "dns_records", status=404)
    world.delete()
    assert not world.cf.live()


def test_kubernetes_outage_is_not_a_vanished_object(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.launch()
    world.tick()

    def _down(**_: Any) -> Any:
        raise ApiException(status=500)

    monkeypatch.setattr(world.k8s, "get_namespaced_custom_object", _down)
    with pytest.raises(ApiException):
        world.delete()
    assert len(world.cf.live()) == len(world.cf.records) == 1

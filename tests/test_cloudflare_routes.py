"""Operator side: a route per launch and the VastTunnel objects that follow it."""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from kubernetes.client import ApiException

from tests.pki import PkiK8s
from tests.test_direct_lookup import V2, _no_template_writes, _publish  # noqa: F401 -- fixtures
from tests.test_enrollment import _sync, pki  # noqa: F401 -- fixtures
from tests.test_launch_revision import _asked, _change
from tests.test_operations import World, world  # noqa: F401
from vastai_operator import enrollment
from vastai_operator.cloudflare import naming, routes
from vastai_operator.cloudflare.settings import CloudflareSettings
from vastai_operator.config import CONFIG
from vastai_operator.handlers import instance

SETTINGS = {
    "accountId": "a" * 32, "zoneId": "b" * 32, "zone": "example.com",
    "roles": {"media-5090": {"port": 8000}},
}


def _use(monkeypatch: pytest.MonkeyPatch, **change: Any) -> None:
    settings = CloudflareSettings.from_json(json.dumps(SETTINGS | change))
    config = dataclasses.replace(CONFIG, cloudflare=settings)
    monkeypatch.setattr(naming, "CONFIG", config)
    monkeypatch.setattr(routes, "CONFIG", config)


@pytest.fixture
def cloudflare(world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch) -> PkiK8s:
    monkeypatch.setattr(routes, "_custom", lambda: world.k8s)
    _use(monkeypatch)
    return pki


def _tunnels(world: World) -> dict[int, dict[str, Any]]:
    return {obj["spec"]["rentalId"]: obj for (kind, _), obj in world.k8s.objects.items()
            if kind == "vasttunnels"}


async def test_tunnel_is_requested_once_the_rental_is_confirmed(
    world: World, cloudflare: PkiK8s
) -> None:
    rental = await world.launch()
    env = _asked(world)["env"]
    assert not _tunnels(world), "the rental is not seen on Vast.ai yet"
    await _sync(world)
    await _sync(world)
    (tunnel,) = _tunnels(world).values()
    host = env[naming.HOSTNAME_ENV]
    assert host == f"inst-{env[naming.ROUTE_ID_ENV]}.example.com"
    assert tunnel["spec"] == {
        "instance": {"name": "inst", "uid": "uid-inst"}, "rentalId": rental, "generation": 1,
        "role": "media-5090", "route": {"id": env[naming.ROUTE_ID_ENV], "hostname": host},
    }
    assert tunnel["metadata"]["name"] == env["VASTOP_LAUNCH_ID"]
    (owner,) = tunnel["metadata"]["ownerReferences"]
    assert (owner["kind"], owner["uid"]) == ("VastInstance", "uid-inst")
    assert "blockOwnerDeletion" not in owner


async def test_rental_learns_the_url_of_the_broker(
    world: World, cloudflare: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert naming.launch_env({"id": "x", "hostname": "y"}).keys() == {
        naming.ROUTE_ID_ENV, naming.HOSTNAME_ENV}
    config = dataclasses.replace(naming.CONFIG, connector_url="https://broker.example.com")
    monkeypatch.setattr(naming, "CONFIG", config)
    assert naming.launch_env(None) == {}
    await world.launch()
    assert _asked(world)["env"]["VASTOP_CONNECTOR_URL"] == "https://broker.example.com"


async def test_replacement_has_its_own_tunnel(world: World, cloudflare: PkiK8s) -> None:
    old = await world.launch()
    await _sync(world)
    before = _tunnels(world)[old]
    _publish(world, V2)
    await _change(world, version="0.0.2")
    for _ in range(3):
        await _sync(world)
    after = _tunnels(world)
    assert list(after) == [world.status["instanceId"]] != [old]
    assert after.popitem()[1]["spec"]["route"] != before["spec"]["route"]


async def test_deleted_instance_leaves_no_wanted_tunnel(world: World, cloudflare: PkiK8s) -> None:
    await world.launch()
    await _sync(world)
    await world.run(instance.on_delete)
    assert not cloudflare.records, "the garbage collector removes the VastTunnel"


async def test_tunnel_on_its_way_out_is_not_deleted_twice(
    world: World, cloudflare: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.launch()
    await _sync(world)
    (tunnel,) = _tunnels(world).values()
    tunnel["metadata"]["deletionTimestamp"] = "now"
    cloudflare.records[0]["spec"]["revokedAt"] = "now"
    monkeypatch.setattr(world.k8s, "delete_namespaced_custom_object", None)
    await routes.reconcile(instance.Ref("default", "inst", "uid-inst"))


@pytest.mark.parametrize("status, fails", [(404, False), (500, True)])
async def test_failed_delete(
    world: World, cloudflare: PkiK8s, monkeypatch: pytest.MonkeyPatch, status: int, fails: bool
) -> None:
    await world.launch()
    await _sync(world)
    cloudflare.records[0]["spec"]["revokedAt"] = "now"

    def _delete(**_: Any) -> None:
        raise ApiException(status=status)

    monkeypatch.setattr(world.k8s, "delete_namespaced_custom_object", _delete)
    ref = instance.Ref("default", "inst", "uid-inst")
    if fails:
        with pytest.raises(enrollment.EnrollmentError, match="delete VastTunnel: 500"):
            await routes.reconcile(ref)
    else:
        await routes.reconcile(ref)


async def test_tunnel_trouble_does_not_stop_the_sync(
    world: World, cloudflare: PkiK8s, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await world.launch()

    def _refuse(**_: Any) -> None:
        raise ApiException(status=403)

    monkeypatch.setattr(world.k8s, "create_namespaced_custom_object", _refuse)
    await _sync(world)
    assert world.status["phase"] == "Running"
    assert "cannot create VastTunnel: 403" in caplog.text


async def test_role_without_a_route(
    world: World, cloudflare: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, roles={"other": {"port": 1}})
    await world.launch()
    await _sync(world)
    assert naming.HOSTNAME_ENV not in _asked(world)["env"]
    assert "route" not in cloudflare.records[0]["spec"]
    assert not _tunnels(world)


@pytest.mark.parametrize("worker, label", [
    ("GPU_pool.a", "gpu-pool-a"), ("x" * 80, "x" * 26), ("...", "worker"),
    ("a" * 25 + "-b", "a" * 25),
])
def test_hostname_is_a_valid_dns_label(
    monkeypatch: pytest.MonkeyPatch, worker: str, label: str
) -> None:
    _use(monkeypatch)
    route = naming.new_route("media-5090", worker)
    assert route is not None
    first = route["hostname"].split(".")[0]
    assert first == f"{label}-{route['id']}"
    assert len(first) <= 63


def test_real_client() -> None:
    assert type(routes._custom()).__name__ == "CustomObjectsApi"

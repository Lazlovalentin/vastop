"""Launch records: made before a rental, bound to it, revoked before it ends.

The real SDK talks to tests/fakevast over HTTP. The records live in a second
in-memory cluster, ``pki``, which the enrollment service of the last tests uses
over real HTTPS.
"""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import kopf
import pytest
from kubernetes.client import ApiException

from tests.pki import ENROLLMENTS, Ca, PkiK8s, make_csr, new_key, now, uri
from tests.test_direct_lookup import (  # noqa: F401 -- fixtures
    BLUE_GREEN,
    IMAGE,
    POLICY,
    V2,
    _no_template_writes,
    _policy,
    _publish,
    _spec,
)
from tests.test_enrollment_service import Service, Worker
from tests.test_launch_revision import _asked, _change
from tests.test_operations import World, _alert_recreate, world  # noqa: F401
from vastai_operator import enrollment, labels, leadership, releases
from vastai_operator.config import CONFIG, OperatorConfig
from vastai_operator.enrollment import TOKEN_ENV, URL_ENV, EnrollmentError
from vastai_operator.handlers import instance
from vastai_operator.leadership import NotLeaderError, NotSentError
from vastai_operator.release_policy import ReleasePolicy

URL = "https://enroll.example.com:8443"
PAST = "2026-01-01T00:00:00+00:00"


@pytest.fixture
def pki(
    world: World, _no_template_writes: None, monkeypatch: pytest.MonkeyPatch
) -> PkiK8s:
    """Enrollment is on for the only role; its first version is published."""
    cluster = PkiK8s(Ca())
    config = dataclasses.replace(CONFIG, enrollment_url=URL)
    monkeypatch.setattr(enrollment, "CONFIG", config)
    monkeypatch.setattr(releases, "CONFIG", config)
    monkeypatch.setattr(enrollment, "_custom", lambda: cluster)
    _enroll(monkeypatch, True)
    _publish(world)
    return cluster


def _enroll(monkeypatch: pytest.MonkeyPatch, on: bool, **policy: Any) -> None:
    role = {"images": [IMAGE], "enrollment": on}
    _policy(monkeypatch, {**POLICY, "roles": {"media-5090": role}, **policy})


async def _sync(world: World) -> None:
    await world.run(instance.sync_status)


def _spec_of(record: dict[str, Any]) -> dict[str, Any]:
    spec: dict[str, Any] = record["spec"]
    return spec


def _by_rental(pki: PkiK8s) -> dict[Any, dict[str, Any]]:
    return {record["spec"].get("rentalId"): record["spec"] for record in pki.records}


# ---------- a launch ----------


async def test_record_exists_before_the_rental(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, seen = world.vast.create_instance, []

    def _spy(offer_id: int, body: dict[str, Any]) -> Any:
        seen.append([record["metadata"]["name"] for record in pki.records])
        return real(offer_id, body)

    monkeypatch.setattr(world.vast, "create_instance", _spy)
    iid = await world.launch()
    env = _asked(world)["env"]
    launch_id = env["VASTOP_LAUNCH_ID"]
    assert seen == [[launch_id]]
    assert labels.operation_id(world.rentals[iid]["label"]) == launch_id
    assert env[URL_ENV] == URL

    (record,) = pki.records
    spec = _spec_of(record)
    assert spec["tokenDigest"] == enrollment.token_digest(env[TOKEN_ENV])
    assert spec["instance"] == {"namespace": "default", "name": "inst", "uid": "uid-inst"}
    assert (spec["role"], spec["version"], spec["generation"]) == ("media-5090", "0.0.1", 1)
    assert spec["templateHash"] == world.rentals[iid]["template_hash_id"]
    assert "rentalId" not in spec, "not trusted before it is seen on Vast.ai"
    await _sync(world)
    assert spec["rentalId"] == iid


async def test_token_stays_out_of_status_logs_and_records(
    world: World, pki: PkiK8s, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await world.launch()
    token = _asked(world)["env"][TOKEN_ENV]
    await _sync(world)
    assert len(token) == 64
    kept = repr(world.k8s.objects) + repr(world.k8s.status_patches) + repr(pki.objects)
    assert token not in kept + caplog.text


async def test_echoed_token_is_removed_from_an_error(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        world.vast, "create_instance", lambda _, body: (400, {"msg": f"bad env {body['env']}"})
    )
    with pytest.raises(kopf.TemporaryError) as caught:
        await world.run(instance.on_create)
    token = _asked(world)["env"][TOKEN_ENV]
    assert token not in str(caught.value) + repr(world.k8s.objects)


async def test_every_launch_has_its_own_token_and_generation(world: World, pki: PkiK8s) -> None:
    await world.launch()
    first = _asked(world)["env"]
    _publish(world, V2)
    await _change(world, version="0.0.2")
    second = _asked(world)["env"]
    assert first[TOKEN_ENV] != second[TOKEN_ENV]
    assert first["VASTOP_LAUNCH_ID"] != second["VASTOP_LAUNCH_ID"]
    assert sorted(record["spec"]["generation"] for record in pki.records) == [1, 2]
    assert world.status["launchGeneration"] == 2


async def test_refused_offer_leaves_no_record(world: World, pki: PkiK8s) -> None:
    world.vast.offers[1]["rented"] = True
    await world.launch()
    (record,) = pki.records
    assert record["metadata"]["name"] == _asked(world)["env"]["VASTOP_LAUNCH_ID"]
    assert record["spec"]["generation"] == 2


async def test_failed_discard_does_not_stop_the_launch(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _broken(**_: Any) -> None:
        raise ApiException(status=500)

    monkeypatch.setattr(pki, "delete_namespaced_custom_object", _broken)
    world.vast.offers[1]["rented"] = True
    await world.launch()
    assert "not removed yet" in caplog.text
    assert len(pki.records) == 2


async def test_no_rental_without_a_record(world: World, pki: PkiK8s) -> None:
    pki.down = True
    with pytest.raises(EnrollmentError, match="500"):
        await world.run(instance.on_create)
    assert world.creates() == 0
    assert "operation" not in world.status, "nothing was sent, so nothing has to be settled"
    pki.down = False
    await world.launch()
    assert world.creates() == 1


# ---------- opt-in ----------


async def test_role_without_enrollment(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enroll(monkeypatch, False)
    await world.launch()
    await _sync(world)
    assert pki.records == []
    env = _asked(world)["env"]
    assert "VASTOP_LAUNCH_ID" in env
    assert not {URL_ENV, TOKEN_ENV} & set(env)


async def test_switched_off_calls_no_registry(
    world: World, _no_template_writes: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(enrollment, "_custom", lambda: pytest.fail("enrollment is off"))
    _publish(world)
    await world.launch()
    await _sync(world)
    await _alert_recreate(world)
    await world.run(instance.on_delete)
    assert world.rentals == {}


async def test_enrollment_does_not_change_the_revision(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enroll(monkeypatch, False)
    iid = await world.launch()
    revision = world.status["launchRevision"]
    _enroll(monkeypatch, True)
    for _ in range(3):
        await _sync(world)
    assert list(world.rentals) == [iid], "switching it on replaces no rental"
    assert world.status["launchRevision"] == revision
    assert pki.records == [], "a rental from before gets no identity"


@pytest.mark.parametrize("name", [TOKEN_ENV, URL_ENV])
async def test_manifest_cannot_set_the_variables(world: World, pki: PkiK8s, name: str) -> None:
    world.obj["spec"]["envOverrides"] = {name: "mine"}
    with pytest.raises(kopf.TemporaryError):
        await world.run(instance.on_create)
    assert world.creates() == 0
    assert pki.records == []


def test_configuration_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = ReleasePolicy.from_json(
        '{"creatorIds": {"default": 1}, "roles": {"a": {"images": ["i"], "enrollment": true}}}')
    assert OperatorConfig(enrollment_url=URL, release_policy=policy).enrollment_url == URL
    for bad in (
        {"release_policy": policy}, {"enrollment_url": "http://enroll.example.com"},
        {"enrollment_url": "https://a b"}, {"connector_url": "http://broker.example.com"},
        {"enrollment_ttl_seconds": 60},
        {"enrollment_ttl_seconds": 90000}, {"enrollment_ttl_seconds": float("nan")},
    ):
        with pytest.raises(ValueError):
            OperatorConfig(**bad)
    monkeypatch.setenv("VAST_ENROLLMENT_URL", URL)
    monkeypatch.setenv("VAST_ENROLLMENT_TRUST_DOMAIN", "gpu.example.com")
    monkeypatch.setenv("VAST_CONNECTOR_URL", "https://broker.example.com")
    config = OperatorConfig.from_env()
    assert config.connector_url == "https://broker.example.com"
    assert (config.enrollment_url, config.enrollment_trust_domain) == (URL, "gpu.example.com")


def test_policy_flag_must_be_a_boolean() -> None:
    with pytest.raises(ValueError, match="enrollment must be true or false"):
        ReleasePolicy.from_json('{"roles": {"a": {"images": ["i"], "enrollment": "yes"}}}')


# ---------- binding ----------


async def test_restart_before_the_result_binds_the_adopted_rental(
    world: World, pki: PkiK8s
) -> None:
    """The operator died after the create: one rental, one record, one identity."""
    await world.run(instance.on_create, crash=True)
    iid = await world.launch()
    await _sync(world)
    assert world.creates() == 1
    assert list(_by_rental(pki)) == [iid]


async def test_restart_before_the_bind(world: World, pki: PkiK8s) -> None:
    iid = await world.launch()
    pki.down = True
    await _sync(world)
    assert world.status["instanceId"] == iid, "the rental is still mirrored"
    pki.down = False
    await _sync(world)
    assert list(_by_rental(pki)) == [iid]


@pytest.mark.parametrize("found", ["another-hash", None])
async def test_foreign_hash_gets_no_identity(
    world: World, pki: PkiK8s, caplog: pytest.LogCaptureFixture, found: str | None
) -> None:
    iid = await world.launch()
    world.rentals[iid]["template_hash_id"] = found
    await _sync(world)
    assert list(_by_rental(pki)) == [None]
    assert "gets no identity" in caplog.text


@pytest.mark.parametrize(
    "label",
    [None, "inst", "vastop/inst/uid-other/{op}", "vastop/inst/uid-inst/ffffffffffff"],
)
async def test_foreign_label_gets_no_identity(
    world: World, pki: PkiK8s, label: str | None
) -> None:
    iid = await world.launch()
    operation = labels.operation_id(world.rentals[iid]["label"])
    world.rentals[iid]["label"] = label and label.format(op=operation)
    await _sync(world)
    assert list(_by_rental(pki)) == [None]


async def test_t20_manual_rental_with_a_similar_name(world: World, pki: PkiK8s) -> None:
    iid = await world.launch()
    manual = world.manual_rental("vastop/inst")
    await _sync(world)
    assert list(_by_rental(pki)) == [iid]
    await world.run(instance.on_delete)
    assert pki.records == []
    assert list(world.rentals) == [manual]


async def test_bind_loses_against_a_newer_record(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await world.launch()
    (record,) = pki.records
    real = pki.list_namespaced_custom_object

    def _list(**kw: Any) -> Any:
        listing = real(**kw)
        record["metadata"]["resourceVersion"] += "0"
        return listing

    monkeypatch.setattr(pki, "list_namespaced_custom_object", _list)
    await _sync(world)
    assert "rentalId" not in record["spec"]
    assert "not up to date" in caplog.text


# ---------- expiry ----------


async def test_unused_record_is_removed_after_its_token_expired(
    world: World, pki: PkiK8s
) -> None:
    await world.launch()
    _spec_of(pki.records[0])["expiresAt"] = PAST
    await _sync(world)
    assert pki.records == []


async def test_revoked_record_is_kept_while_a_certificate_may_live(
    world: World, pki: PkiK8s
) -> None:
    await world.launch()
    await _sync(world)
    (record,) = pki.records
    record["spec"]["revokedAt"] = now().isoformat()
    await _sync(world)
    assert pki.records == [record]
    record["spec"]["revokedAt"] = PAST
    await _sync(world)
    assert pki.records == []


# ---------- revocation ----------


@pytest.mark.parametrize("strategy", [{}, BLUE_GREEN], ids=["Recreate", "BlueGreen"])
async def test_replacement_revokes_the_old_identity_first(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch, strategy: dict[str, Any]
) -> None:
    world.obj["spec"] = _spec(**strategy)
    old = await world.launch()
    await _sync(world)
    real, revoked = world.vast.destroy, []

    def _spy(rental: int) -> Any:
        revoked.append((rental, "revokedAt" in _by_rental(pki)[rental]))
        return real(rental)

    monkeypatch.setattr(world.vast, "destroy", _spy)
    _publish(world, V2)
    await _change(world, version="0.0.2", **strategy)
    await _sync(world)
    assert revoked == [(old, True)]
    (new,) = world.rentals
    records = _by_rental(pki)
    assert set(records) == {old, new}
    assert "revokedAt" not in records[new]
    assert (records[new]["version"], records[new]["generation"]) == ("0.0.2", 2)


async def test_blue_green_replacement_has_an_identity_before_the_switch(
    world: World, pki: PkiK8s
) -> None:
    strategy = {"updateStrategy": {"type": "BlueGreen", "requireHealthy": True},
                "healthCheck": {"port": 8080}}
    world.obj["spec"] = _spec(**strategy)
    old = await world.launch()
    await _sync(world)
    world.vast.faults.boot_seconds = 60
    _publish(world, V2)
    await _change(world, version="0.0.2", **strategy)
    new = world.status["rolloverInstanceId"]
    await _sync(world)
    records = _by_rental(pki)
    assert set(records) == {old, new}
    assert not any("revokedAt" in spec for spec in records.values())


async def test_no_destroy_while_the_identity_cannot_be_revoked(
    world: World, pki: PkiK8s
) -> None:
    iid = await world.launch()
    await _sync(world)
    pki.down = True
    with pytest.raises(EnrollmentError):
        await _alert_recreate(world)
    with pytest.raises(EnrollmentError):
        await world.run(instance.on_delete)
    assert list(world.rentals) == [iid]


async def test_preflight_before_the_old_rental_is_destroyed(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RBAC allows the revocation but no new record: the old rental has to stay."""
    iid = await world.launch()
    await _sync(world)

    def _forbidden(**_: Any) -> Any:
        raise ApiException(status=403)

    monkeypatch.setattr(pki, "create_namespaced_custom_object", _forbidden)
    with pytest.raises(EnrollmentError, match="403"):
        await _alert_recreate(world)
    assert list(world.rentals) == [iid]
    assert "revokedAt" not in _by_rental(pki)[iid]


async def test_alert_recreate_moves_the_identity(world: World, pki: PkiK8s) -> None:
    old = await world.launch()
    await _sync(world)
    new = await _alert_recreate(world)
    await _sync(world)
    records = _by_rental(pki)
    assert "revokedAt" in records[old]
    assert "revokedAt" not in records[new]


async def test_lost_rental_is_revoked(world: World, pki: PkiK8s) -> None:
    iid = await world.launch()
    await _sync(world)
    del world.rentals[iid]
    await _sync(world)
    assert "revokedAt" not in _by_rental(pki)[iid], "one missing answer is not enough"
    await _sync(world)
    assert _by_rental(pki)[iid]["revokedReason"] == "the rental is gone from Vast.ai"


async def test_rental_that_left_the_status_is_revoked(world: World, pki: PkiK8s) -> None:
    iid = await world.launch()
    await _sync(world)
    world.status["instanceId"] = world.manual_rental("other")
    await _sync(world)
    assert "does not use" in _by_rental(pki)[iid]["revokedReason"]


@pytest.mark.parametrize("policy", [None, "ObserveOnly"])
async def test_delete_removes_every_identity(
    world: World, pki: PkiK8s, policy: str | None
) -> None:
    iid = await world.launch()
    await _sync(world)
    pki.add(ENROLLMENTS, "f" * 12, metadata={"labels": {enrollment.OWNER_LABEL: "uid-other"}})
    if policy:
        world.obj["spec"]["managementPolicy"] = policy
    await world.run(instance.on_delete)
    assert [record["metadata"]["name"] for record in pki.records] == ["f" * 12]
    assert (iid in world.rentals) is bool(policy)


async def test_observe_only_binds_nothing(world: World, pki: PkiK8s) -> None:
    await world.launch()
    world.obj["spec"]["managementPolicy"] = "ObserveOnly"
    await _sync(world)
    assert list(_by_rental(pki)) == [None]


# ---------- the active operator only ----------


async def test_standby_changes_no_record(
    world: World, pki: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.launch()
    await _sync(world)

    def _lost() -> None:
        raise NotLeaderError("lost the lease")

    monkeypatch.setattr(leadership, "guard", _lost)
    before = repr(pki.objects)
    with pytest.raises(NotSentError):
        await enrollment.remove_all("uid-inst")
    assert repr(pki.objects) == before


async def test_unexpected_error_names_only_its_type(
    pki: PkiK8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(**_: Any) -> Any:
        raise OSError("some detail")

    monkeypatch.setattr(pki, "list_namespaced_custom_object", _broken)
    with pytest.raises(EnrollmentError, match="OSError") as caught:
        await enrollment.remove_all("uid-inst")
    assert "some detail" not in str(caught.value)


async def test_delete_of_a_missing_record_is_done(pki: PkiK8s) -> None:
    await enrollment.discard("f" * 12)


def test_client_is_made_on_demand() -> None:
    assert type(enrollment._custom()).__name__ == "CustomObjectsApi"


# ---------- operator, Vast.ai and the service together ----------


@pytest.fixture
def service(pki: PkiK8s, tmp_path: Path) -> Iterator[Service]:
    running = Service(tmp_path, pki)
    yield running
    running.stop()


async def _bootstrap(world: World, service: Service, rental: int, generation: int) -> Worker:
    """What the agent does with nothing but its env."""
    env = _asked(world)["env"]
    where = {"token": env[TOKEN_ENV], "launch_id": env["VASTOP_LAUNCH_ID"]}
    code, answer, _ = await asyncio.to_thread(service.ask_identity, **where)
    assert (code, answer.get("identity")) == (200, uri(rental, generation).value)
    key = new_key()
    csr = make_csr(uri(rental, generation), key=key)
    await asyncio.to_thread(service.enroll, csr, **where)
    code, answer, _ = await asyncio.to_thread(service.enroll, csr, **where)
    assert code == 200
    return Worker(key, answer["certificate"], csr)


async def test_life_of_an_identity(world: World, pki: PkiK8s, service: Service) -> None:
    first = await world.launch()
    env = _asked(world)["env"]
    where = {"token": env[TOKEN_ENV], "launch_id": env["VASTOP_LAUNCH_ID"]}
    assert (await asyncio.to_thread(service.ask_identity, **where))[0] == 202
    await _sync(world)
    old = await _bootstrap(world, service, first, 1)

    second = await _alert_recreate(world)
    assert second is not None
    await _sync(world)
    code, _, _ = await asyncio.to_thread(
        service.renew, old, make_csr(uri(first)), where["launch_id"])
    assert code == 403, "T06: the earlier generation does not come back"
    await _bootstrap(world, service, second, 2)

    await world.run(instance.on_delete)
    assert pki.records == []
    assert pki.requests == []
    assert (await asyncio.to_thread(service.ask_identity, **where))[0] == 401
    assert world.creates() == 2

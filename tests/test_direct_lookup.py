"""Versioned templateRef: found on Vast.ai by name and owner, then rented.

The real SDK talks to tests/fakevast over HTTP. There is no VastTemplate, no
GitLab and no list of releases in these tests, and the operator is in preserve
mode: ``_no_template_writes`` checks after every test that Vast.ai saw no
template write.
"""

# ruff: noqa: F811 -- the imported fixture and the arguments share a name
from __future__ import annotations

import dataclasses
import datetime as dt
import json
from collections.abc import Iterator
from typing import Any

import kopf
import pytest

from tests.test_operations import (  # noqa: F401 -- world is a fixture
    NS,
    World,
    _alert_recreate,
    _short_sdk_timeout,
    world,
)
from vastai_operator import releases, resolver, vast_client
from vastai_operator.handlers import instance
from vastai_operator.operations import OperationBlocked
from vastai_operator.release_policy import ReleasePolicy
from vastai_operator.releases import TemplateUnresolved
from vastai_operator.template_policy import TemplatePolicy

IMAGE = "registry.example.com/media-worker"
DIGEST = "@sha256:" + "a" * 64
V1, V2 = "media-5090-v0.0.1", "media-5090-v0.0.2"
OWNER = 1
POLICY = {"creatorIds": {"default": OWNER}, "roles": {"media-5090": {"images": [IMAGE]}}}


def _spec(version: str = "0.0.1", **extra: Any) -> dict[str, Any]:
    ref = {"name": "media-5090", "version": version}
    return {"templateRef": ref, "orderRef": {"name": "ord"}, **extra}


BLUE_GREEN = {"updateStrategy": {"type": "BlueGreen", "requireHealthy": False}}


@pytest.fixture(autouse=True)
def _no_template_writes(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _policy(monkeypatch, POLICY)
    monkeypatch.setattr(
        vast_client, "CONFIG", dataclasses.replace(vast_client.CONFIG, preserve_templates=True)
    )
    del world.k8s.objects[("vasttemplates", "tmpl")]
    world.obj["spec"] = _spec()
    yield
    writes = [c for c in world.vast.calls
              if c["path"] == "/api/v0/template/" and c["method"] != "GET"]
    assert writes == []


def _policy(monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any]) -> None:
    config = dataclasses.replace(
        releases.CONFIG, release_policy=ReleasePolicy.from_json(json.dumps(policy))
    )
    monkeypatch.setattr(releases, "CONFIG", config)


def _publish(world: World, name: str = V1, **fields: Any) -> dict[str, Any]:
    row = {"image": f"{IMAGE}:v8.3.0{DIGEST}", "env": "-e ROLE=media -p 8080:8080",
           "onstart": "/app/start.sh", "docker_login_repo": "registry.example.com",
           "docker_login_user": "u", "docker_login_pass": "s3cret"}
    return world.vast.add_template(name=name, **row | fields)


def _condition(world: World) -> tuple[str, str]:
    (condition,) = world.status["conditions"]
    return condition["status"], condition["reason"]


def _searches(world: World) -> list[dict[str, Any]]:
    return [json.loads(c["query"]["select_filters"]) for c in world.vast.calls
            if c["path"] == "/api/v0/template/"]


def _retry_now(world: World) -> None:
    world.status["templateLookup"]["retryAt"] = "2026-01-01T00:00:00+00:00"


# ---------- a confirmed version ----------


async def test_launches_the_version_by_its_hash(world: World) -> None:
    row = _publish(world)
    iid = await world.launch()
    rental = world.rentals[iid]
    assert rental["template_hash_id"] == row["hash_id"]
    assert rental["image_uuid"] == row["image"]
    assert rental["onstart"] == "/app/start.sh"
    assert _condition(world) == ("True", "TemplateResolved")
    binding = world.status["templateBinding"]
    assert binding == {
        "name": "media-5090", "version": "0.0.1", "fullName": V1, "creatorId": OWNER,
        "id": row["id"], "hashId": row["hash_id"], "fingerprint": binding["fingerprint"],
    }
    assert binding["fingerprint"].startswith("sha256:")
    assert world.status["resolvedTemplate"] == "media-5090@v0.0.1"


async def test_search_asks_for_exact_name_and_owner(world: World) -> None:
    row = _publish(world)
    await world.launch()
    exact = {"name": {"eq": V1}, "creator_id": {"eq": OWNER}}
    assert _searches(world) == [exact, exact | {"hash_id": {"eq": row["hash_id"]}}]


async def test_binding_is_stored_before_the_create(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _publish(world)
    seen: list[Any] = []
    real = world.vast.create_instance

    def _spy(offer_id: int, body: dict[str, Any]) -> Any:
        seen.append(world.status["candidateTemplateBinding"]["hashId"])
        seen.append(world.status["operation"]["rental"]["templateBinding"]["hashId"])
        return real(offer_id, body)

    monkeypatch.setattr(world.vast, "create_instance", _spy)
    await world.launch()
    assert seen == [row["hash_id"]] * 2


async def test_credentials_of_the_template_stay_out_of_the_status(world: World) -> None:
    _publish(world)
    await world.launch()
    assert "s3cret" not in repr(world.k8s.status_patches)


async def test_steady_state_does_not_search(world: World) -> None:
    _publish(world)
    iid = await world.launch()
    searches = len(_searches(world))
    world.vast.templates.clear()
    for _ in range(3):
        await world.run(instance.sync_status)
    assert len(_searches(world)) == searches
    assert list(world.rentals) == [iid]


# ---------- an unconfirmed version rents and destroys nothing ----------


def _nothing(world: World, name: str) -> None:
    return


def _other_case(world: World, name: str) -> None:
    world.vast.faults.template_search_ignores_filters = True
    _publish(world, name.replace("media", "Media"))


def _longer_name(world: World, name: str) -> None:
    world.vast.faults.template_search_ignores_filters = True
    _publish(world, name + "0")


def _foreign(world: World, name: str) -> None:
    world.vast.faults.template_search_ignores_filters = True
    _publish(world, name, creator_id=2)


def _public(world: World, name: str) -> None:
    _publish(world, name, private=False)


def _other_image(world: World, name: str) -> None:
    _publish(world, name, image=f"registry.example.com/other:v1{DIGEST}")


def _twice_on_two_pages(world: World, name: str) -> None:
    _publish(world, name)
    _publish(world, name)
    world.vast.faults.template_page_size = 1


def _busy(world: World, name: str) -> None:
    _publish(world, name)
    world.vast.faults.template_search_status = [429]


def _broken(world: World, name: str) -> None:
    _publish(world, name)
    world.vast.faults.template_search_status = [502]


def _cut_off(world: World, name: str) -> None:
    for _ in range(vast_client.TEMPLATE_SEARCH_LIMIT):
        _publish(world, name)


FAILURES = [
    (_nothing, "TemplateNotFound"),
    (_other_case, "TemplateNotFound"),
    (_longer_name, "TemplateNotFound"),
    (_foreign, "TemplateRejected"),
    (_public, "TemplateRejected"),
    (_other_image, "TemplateRejected"),
    (_twice_on_two_pages, "TemplateAmbiguous"),
    (_busy, "TemplateLookupFailed"),
    (_broken, "TemplateLookupFailed"),
    (_cut_off, "TemplateLookupFailed"),
]


@pytest.mark.parametrize(("arrange", "reason"), FAILURES)
async def test_nothing_is_rented(world: World, arrange: Any, reason: str) -> None:
    arrange(world, V1)
    with pytest.raises(TemplateUnresolved, match=reason) as caught:
        await world.run(instance.on_create)
    assert caught.value.reason == reason
    assert _condition(world) == ("False", reason)
    assert world.creates() == 0
    assert "templateBinding" not in world.status


@pytest.mark.parametrize("strategy", [{}, BLUE_GREEN], ids=["Recreate", "BlueGreen"])
@pytest.mark.parametrize(("arrange", "reason"), FAILURES)
async def test_the_serving_rental_stays(
    world: World, arrange: Any, reason: str, strategy: dict[str, Any]
) -> None:
    _publish(world)
    iid = await world.launch()
    active = world.status["templateBinding"]
    world.obj["spec"] = _spec("0.0.2", **strategy)
    arrange(world, V2)
    await world.run(instance.sync_status)
    await world.run(instance.sync_status)
    assert list(world.rentals) == [iid]
    assert world.destroys() == []
    assert world.creates() == 1
    assert _condition(world) == ("False", reason)
    assert world.status["phase"] == "Running", "the rental is still mirrored"
    assert world.status["templateBinding"] == active


async def test_search_timeout(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(world)
    _short_sdk_timeout(monkeypatch, world, 0.2)
    world.vast.faults.template_search_delay_seconds = 0.6
    with pytest.raises(TemplateUnresolved, match="TemplateLookupFailed"):
        await world.run(instance.on_create)
    assert len(_searches(world)) == 1, "the SDK must not repeat the search on its own"
    assert world.creates() == 0


async def test_foreign_template_does_not_hide_ours(world: World) -> None:
    _foreign(world, V1)
    ours = _publish(world)
    iid = await world.launch()
    assert world.rentals[iid]["template_hash_id"] == ours["hash_id"]


async def test_one_template_repeated_on_the_next_page_is_one(world: World) -> None:
    row = _publish(world)
    world.vast.faults.template_page_size = 1
    world.vast.templates[-1] = row
    await world.launch()
    assert _condition(world)[0] == "True"


@pytest.mark.parametrize(
    "answer",
    [[], {}, {"success": True}, {"success": True, "templates": []},
     {"success": False, "msg": "other"}, {"success": True, "templates": "x"},
     {"success": True, "templates": [{}], "next_token": "1"}],
)
async def test_unknown_answers_are_a_failed_search(
    world: World, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    monkeypatch.setattr(world.vast, "search_templates", lambda query, after: (200, answer))
    with pytest.raises(TemplateUnresolved, match="TemplateLookupFailed"):
        await world.run(instance.on_create)


# ---------- a version that changed ----------


@pytest.mark.parametrize(
    ("change", "named"),
    [({"hash_id": "f" * 32}, "hashId"), ({"onstart": "/app/other.sh"}, "fingerprint")],
)
async def test_changed_version_is_refused(
    world: World, change: dict[str, Any], named: str
) -> None:
    row = _publish(world)
    iid = await world.launch()
    pinned = world.status["templateBinding"]
    row.update(change)
    world.obj["spec"]["restartPolicy"] = "Always"
    world.status.update(workerHealthy=False, lastLaunchTime="2026-01-01T00:00:00+00:00")
    await world.run(instance.sync_status)
    assert _condition(world) == ("False", "TemplateDrifted")
    assert named in world.status["conditions"][0]["message"]
    assert list(world.rentals) == [iid], "an unhealthy rental is better than none"
    assert world.status["templateBinding"] == pinned


async def test_version_published_again_under_a_new_id_is_refused(world: World) -> None:
    row = _publish(world)
    await world.launch()
    del world.vast.templates[row["id"]]
    _publish(world)
    world.vast.instances.clear()
    world.obj["spec"]["restartPolicy"] = "Always"
    world.status["lastLaunchTime"] = "2026-01-01T00:00:00+00:00"
    await world.run(instance.sync_status)
    assert _condition(world) == ("False", "TemplateDrifted")
    assert world.rentals == {}


async def test_version_is_pinned_by_a_launch_that_failed(world: World) -> None:
    row = _publish(world)
    world.vast.faults.create_status = [400, 400, 400]
    with pytest.raises(kopf.TemporaryError, match="create failed"):
        await world.run(instance.on_create)
    row["onstart"] = "/app/other.sh"
    with pytest.raises(TemplateUnresolved, match="TemplateDrifted"):
        await world.run(instance.on_create)


async def test_template_that_changes_between_the_two_reads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _publish(world)
    real = world.vast.search_templates

    def _change_after(query: dict[str, Any], after: str | None) -> Any:
        answer = real(query, after)
        row["onstart"] = "/app/other.sh"
        return answer

    monkeypatch.setattr(world.vast, "search_templates", _change_after)
    with pytest.raises(TemplateUnresolved, match="TemplateDrifted"):
        await world.run(instance.on_create)
    assert world.creates() == 0


# ---------- backoff, across restarts ----------


async def test_backoff_grows_and_survives_a_restart(world: World) -> None:
    delays = []
    for failures in (1, 2, 3):
        with pytest.raises(TemplateUnresolved) as caught:
            await world.run(instance.on_create)
        delays.append(caught.value.delay)
        assert world.status["templateLookup"]["failures"] == failures
        # Nothing but the status survives a restart; the wait does.
        with pytest.raises(TemplateUnresolved, match="waiting") as again:
            await world.run(instance.on_create)
        assert again.value.reason == "TemplateNotFound"
        assert len(_searches(world)) == failures
        _retry_now(world)
    assert delays[0] < delays[1] < delays[2]
    _publish(world)
    await world.launch()
    assert "templateLookup" not in world.status
    assert _condition(world)[0] == "True"


def test_backoff_is_bounded() -> None:
    assert releases._backoff(1) <= 18
    assert 480 <= releases._backoff(10_000) <= 720


async def test_retry_after_is_honoured(world: World) -> None:
    _busy(world, V1)
    world.vast.faults.retry_after = "300"
    with pytest.raises(TemplateUnresolved) as caught:
        await world.run(instance.on_create)
    assert caught.value.delay == 300
    retry_at = dt.datetime.fromisoformat(world.status["templateLookup"]["retryAt"])
    assert (retry_at - dt.datetime.now(dt.UTC)).total_seconds() > 290


async def test_another_version_does_not_wait_for_the_failed_one(world: World) -> None:
    with pytest.raises(TemplateUnresolved):
        await world.run(instance.on_create)
    _publish(world, V2)
    world.obj["spec"] = _spec("0.0.2")
    await world.launch()
    assert world.status["resolvedTemplate"] == "media-5090@v0.0.2"


# ---------- changing the version ----------


async def _edit(world: World, old: Any, new: Any) -> None:
    field = ("spec", "templateRef", "version")
    await world.run(instance.on_update, diff=(kopf.DiffItem("change", field, old, new),))


async def test_blue_green_to_a_new_version_and_back(world: World) -> None:
    first, second = _publish(world), _publish(world, V2, onstart="/app/new.sh")
    old = await world.launch()
    world.obj["spec"] = _spec("0.0.2", **BLUE_GREEN)
    await _edit(world, "0.0.1", "0.0.2")
    assert old in world.rentals
    assert world.status["templateBinding"]["hashId"] == first["hash_id"]
    assert world.status["rolloverTemplateBinding"]["hashId"] == second["hash_id"]
    await world.run(instance.sync_status)
    assert old not in world.rentals
    assert world.status["templateBinding"]["hashId"] == second["hash_id"]
    assert world.status["previousTemplateBinding"]["hashId"] == first["hash_id"]
    assert "rolloverTemplateBinding" not in world.status

    # The rollback is held to the binding of the version that served before.
    first["onstart"] = "/app/tampered.sh"
    world.obj["spec"] = _spec("0.0.1", **BLUE_GREEN)
    await world.run(instance.sync_status)
    assert _condition(world) == ("False", "TemplateDrifted")
    first["onstart"] = "/app/start.sh"
    _retry_now(world)
    await world.run(instance.sync_status)
    await world.run(instance.sync_status)
    assert world.status["templateBinding"]["hashId"] == first["hash_id"]
    assert len(world.rentals) == 1


async def test_recreate_searches_only_before_the_destroy(world: World) -> None:
    _publish(world)
    second = _publish(world, V2)
    old = await world.launch()
    searches = len(_searches(world))
    world.obj["spec"] = _spec("0.0.2")
    await _edit(world, "0.0.1", "0.0.2")
    (new,) = world.rentals
    assert new != old
    assert world.rentals[new]["template_hash_id"] == second["hash_id"]
    assert len(_searches(world)) == searches + 2


async def test_replayed_change_is_not_carried_out_twice(world: World) -> None:
    _publish(world)
    _publish(world, V2)
    await world.launch()
    world.obj["spec"] = _spec("0.0.2")
    await _edit(world, "0.0.1", "0.0.2")
    await _edit(world, "0.0.1", "0.0.2")
    assert world.creates() == 2


async def test_change_is_ignored_when_refs_may_not_recreate(world: World) -> None:
    _publish(world)
    _publish(world, V2)
    iid = await world.launch()
    world.obj["spec"] = _spec("0.0.2", recreateOnRefChange=False)
    await world.run(instance.sync_status)
    assert list(world.rentals) == [iid]


async def test_versioned_reference_never_reads_a_vasttemplate(world: World) -> None:
    world.k8s.add("vasttemplates", "media-5090", spec={"image": "legacy:v1"},
                  status={"phase": "Ready", "vastTemplateHash": "legacy"})
    with pytest.raises(TemplateUnresolved, match="TemplateNotFound"):
        await world.run(instance.on_create)
    assert world.creates() == 0


async def test_from_a_vasttemplate_to_a_version_and_back(world: World) -> None:
    world.k8s.add("vasttemplates", "media-5090", spec={"image": "legacy:v1"},
                  status={"phase": "Ready", "vastTemplateHash": "legacy", "syncedGeneration": 1})
    world.obj["spec"]["templateRef"] = {"name": "media-5090"}
    await world.launch()
    row = _publish(world)
    world.obj["spec"] = _spec()
    await world.run(instance.sync_status)
    (iid,) = world.rentals
    assert world.rentals[iid]["template_hash_id"] == row["hash_id"]
    await world.run(instance.sync_status)
    assert list(world.rentals) == [iid]
    world.obj["spec"]["templateRef"] = {"name": "media-5090"}
    await world.run(instance.sync_status)
    assert world.status["resolvedTemplate"] == "media-5090@1"
    assert "templateBinding" not in world.status
    assert world.status["previousTemplateBinding"]["hashId"] == row["hash_id"]


async def test_dropping_the_version_is_a_ref_change(world: World) -> None:
    """Also when edits of a VastTemplate do not recreate."""
    world.k8s.add("vasttemplates", "media-5090", spec={"image": "legacy:v1"},
                  status={"phase": "Ready", "vastTemplateHash": "legacy", "syncedGeneration": 1})
    _publish(world)
    old = await world.launch()
    world.obj["spec"]["templateRef"] = {"name": "media-5090"}
    world.obj["spec"]["recreateOnTemplateUpdate"] = False
    await world.run(instance.sync_status)
    assert old not in world.rentals
    assert world.status["resolvedTemplate"] == "media-5090@1"


# ---------- recovery and other launch paths ----------


async def test_crash_after_create_adopts_with_the_binding(world: World) -> None:
    row = _publish(world)
    await world.run(instance.on_create, crash=True)
    world.vast.templates.clear()
    await world.launch()
    assert world.creates() == 1
    assert world.status["templateBinding"]["hashId"] == row["hash_id"]


async def test_rental_of_another_template_is_not_adopted(world: World) -> None:
    _publish(world)
    await world.run(instance.on_create, crash=True)
    (rental,) = world.rentals.values()
    rental["template_hash_id"] = "other"
    with pytest.raises(OperationBlocked):
        await world.run(instance.on_create)
    assert world.creates() == 1


async def test_rental_that_runs_another_template_is_failed(world: World) -> None:
    _publish(world)
    iid = await world.launch()
    world.rentals[iid]["template_hash_id"] = "other"
    await world.run(instance.sync_status)
    assert world.status["phase"] == "Failed"
    assert "not the requested version" in world.status["message"]


async def test_replacement_that_runs_another_template_is_dropped(world: World) -> None:
    _publish(world)
    _publish(world, V2)
    old = await world.launch()
    world.obj["spec"] = _spec("0.0.2", **BLUE_GREEN)
    await world.run(instance.sync_status)
    green = world.status["rolloverInstanceId"]
    world.rentals[green]["template_hash_id"] = "other"
    await world.run(instance.sync_status)
    assert old in world.rentals
    assert green not in world.rentals
    assert world.status["instanceId"] == old


async def test_alert_recreate_uses_the_version(world: World) -> None:
    row = _publish(world)
    old = await world.launch()
    new = await _alert_recreate(world)
    assert new not in (None, old)
    assert world.status["templateBinding"]["hashId"] == row["hash_id"]


async def test_alert_does_not_search_after_the_destroy(world: World) -> None:
    _publish(world)
    await world.launch()
    before = len(_searches(world))
    await _alert_recreate(world)
    assert len(_searches(world)) == before + 2


async def test_alert_keeps_the_rental_when_the_version_is_gone(world: World) -> None:
    _publish(world)
    iid = await world.launch()
    world.vast.templates.clear()
    with pytest.raises(kopf.TemporaryError, match="TemplateNotFound"):
        await _alert_recreate(world)
    assert list(world.rentals) == [iid]


async def test_observe_only_does_not_search(world: World) -> None:
    world.obj["spec"]["managementPolicy"] = "ObserveOnly"
    await world.run(instance.on_create)
    await world.run(instance.sync_status)
    assert _searches(world) == []
    assert "conditions" not in world.status


# ---------- the operator's policy ----------


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        ({}, "no trusted creator id"),
        ({"creatorIds": {"default": OWNER}}, "no role media-5090"),
        ({**POLICY, "roles": {"media-5090": {"images": [IMAGE], "env": []}}}, "env ROLE"),
        ({**POLICY, "roles": {"media-5090": {"images": [IMAGE], "onstart": ["/x"]}}}, "onstart"),
    ],
)
async def test_policy_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any], message: str
) -> None:
    _publish(world)
    _policy(monkeypatch, policy)
    with pytest.raises(TemplateUnresolved, match=message) as caught:
        await world.run(instance.on_create)
    assert caught.value.reason == "TemplateRejected"


async def test_policy_accepts_listed_command_and_env(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish(world)
    role = {"images": [IMAGE], "env": ["ROLE"], "onstart": ["/app/start.sh"]}
    _policy(monkeypatch, {**POLICY, "roles": {"media-5090": role}})
    await world.launch()


async def test_other_account_has_its_own_owner(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolver, "read_secret_value", lambda *args: "k2")
    world.obj["spec"]["apiKeySecretRef"] = {"name": "second"}
    row = _publish(world, creator_id=2)
    with pytest.raises(TemplateUnresolved, match="no trusted creator id"):
        await world.run(instance.on_create)
    _policy(monkeypatch, {**POLICY, "creatorIds": {f"{NS}/second": 2}})
    _retry_now(world)
    iid = await world.launch()
    assert world.rentals[iid]["template_hash_id"] == row["hash_id"]


async def test_malformed_reference_is_rejected_without_a_search(world: World) -> None:
    world.obj["spec"] = _spec("latest")
    with pytest.raises(TemplateUnresolved, match=r"MAJOR\.MINOR\.PATCH"):
        await world.run(instance.on_create)
    assert _searches(world) == []


def test_binding_changes_the_marker() -> None:
    spec = resolver.TemplateSpec(
        name="m", generation=0, image=None, disk_gb=1, env={}, onstart=None, ssh_key=None,
        policy=TemplatePolicy(), binding={"name": "m", "version": "1.2.3"},
    )
    assert spec.resolved_marker == "m@v1.2.3"

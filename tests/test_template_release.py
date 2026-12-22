"""Template controller: one Vast.ai template per release, verified, kept for rollback.

T01: a lost create answer does not register a second template.
T02: a changed image is a new template; drift on Vast.ai stops the rollout;
     credentials and mutable tags are reported or refused; a template still
     in use is not deleted.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import kopf
import pytest

from tests.template_fakes import FakeInstances, FakeTemplateClient, instance
from vastai_operator import vast_client
from vastai_operator.config import CONFIG
from vastai_operator.handlers import template
from vastai_operator.vast_client import VastAPIError

log = logging.getLogger("test")
SPEC: dict[str, Any] = {
    "image": "reg.example.com/worker:v1.0.0",
    "runtype": "args",
    "diskGB": 64,
    "env": {"ROLE": "onnx"},
    "onstart": "/app/start.sh",
}


class _Patch:
    def __init__(self) -> None:
        self.status: dict[str, Any] = {}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeTemplateClient:
    client = FakeTemplateClient()
    monkeypatch.setattr(template, "_client_for", lambda spec, ns: client)
    monkeypatch.setattr(template, "_custom", lambda: FakeInstances())
    return client


def _instances(monkeypatch: pytest.MonkeyPatch, *items: dict[str, Any]) -> None:
    monkeypatch.setattr(template, "_custom", lambda: FakeInstances(*items))


async def _create(spec: dict[str, Any] = SPEC, name: str = "w") -> _Patch:
    patch = _Patch()
    await template.on_create(
        spec=spec, meta={"generation": 1}, patch=patch, namespace="ns", name=name, logger=log
    )
    return patch


async def _update(status: dict[str, Any], spec: dict[str, Any], generation: int) -> _Patch:
    patch = _Patch()
    await template.on_update(
        spec=spec,
        status=status,
        meta={"generation": generation},
        patch=patch,
        namespace="ns",
        name="w",
        logger=log,
    )
    return patch


# ---------- T01: no duplicate create ----------


async def test_lost_create_answer_is_adopted_on_retry(fake: FakeTemplateClient) -> None:
    fake.lose_answer = True
    with pytest.raises(kopf.TemporaryError):
        await _create()
    assert len(fake.templates) == 1, "the first create did register on Vast.ai"

    patch = await _create()  # kopf retries on_create
    assert len(fake.creates) == 1, "the retry adopts instead of creating again"
    assert len(fake.templates) == 1
    assert patch.status["phase"] == "Ready"
    assert patch.status["vastTemplateHash"] == "hash-101"
    assert "Adopted" in patch.status["message"]


async def test_same_name_different_content_is_not_adopted(fake: FakeTemplateClient) -> None:
    await _create()
    patch = await _create(SPEC | {"image": "reg.example.com/worker:v2.0.0"})
    assert len(fake.creates) == 2
    assert patch.status["vastTemplateHash"] == "hash-102"


async def test_rejected_create_writes_failed(fake: FakeTemplateClient) -> None:
    fake.create_error = VastAPIError("400 bad", status_code=400)
    patch = _Patch()
    with pytest.raises(kopf.TemporaryError):
        await template.on_create(
            spec=SPEC, meta={"generation": 1}, patch=patch, namespace="ns", name="w", logger=log
        )
    assert patch.status["phase"] == "Failed"


# ---------- readback ----------


async def test_readback_drift_blocks_ready(fake: FakeTemplateClient) -> None:
    fake.tamper = {"image": "reg.example.com/worker:other"}
    patch = await _create()
    assert patch.status["phase"] == "Drifted"
    assert patch.status["drift"] == ["image differs"]


async def test_template_missing_after_create_is_failed(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _gone(hash_id: str) -> None:
        return None

    monkeypatch.setattr(fake, "get_template", _gone)
    patch = await _create()
    assert patch.status["phase"] == "Failed"


async def test_registry_password_never_reaches_status(fake: FakeTemplateClient) -> None:
    patch = await _create(SPEC | {"imageLogin": "reg.example.com robot s3cr3t-pass"})
    assert patch.status["phase"] == "Ready"
    assert "s3cr3t-pass" not in repr(patch.status)
    assert fake.templates["hash-101"]["docker_login_pass"] == "s3cr3t-pass", (
        "Vast.ai echoes the stored password on readback: use a read-only pull token"
    )


async def test_secret_env_value_never_reaches_status(fake: FakeTemplateClient) -> None:
    fake.tamper = {"env": "-e ROLE=changed"}
    patch = await _create(SPEC | {"env": {"ROLE": "onnx", "REDIS_URL": "redis://:pw123@h:6379"}})
    text = repr(patch.status)
    assert "pw123" not in text and "changed" not in text
    assert "env REDIS_URL missing on Vast.ai" in patch.status["drift"]


# ---------- policy ----------


@pytest.mark.parametrize(
    ("change", "finding"),
    [
        ({"image": "reg.example.com/worker:latest"}, "latest"),
        ({"image": "reg.example.com/worker"}, "no tag"),
        ({"env": {"ROLE": "onnx", "REDIS_PASSWORD": "x"}}, "REDIS_PASSWORD"),
        (
            {
                "env": {"ROLE": "onnx", "EXTRA": "1"},
                "policy": {"enforce": True, "allowedEnv": ["ROLE"]},
            },
            "EXTRA",
        ),
        ({"ports": [8080, 22], "policy": {"enforce": True, "allowedPorts": [8080]}}, "port 22"),
    ],
)
async def test_enforced_policy_refuses_before_any_api_call(
    fake: FakeTemplateClient, change: dict[str, Any], finding: str
) -> None:
    spec = SPEC | {"policy": {"enforce": True}} | change
    patch = _Patch()
    with pytest.raises(kopf.PermanentError, match=finding):
        await template.on_create(
            spec=spec, meta={"generation": 1}, patch=patch, namespace="ns", name="w", logger=log
        )
    assert patch.status["phase"] == "Invalid"
    assert fake.creates == []


async def test_unenforced_policy_only_reports(fake: FakeTemplateClient) -> None:
    patch = await _create(SPEC | {"image": "reg.example.com/worker:latest"})
    assert patch.status["phase"] == "Ready"
    assert patch.status["policyFindings"] == [
        "image reg.example.com/worker:latest uses the mutable tag latest"
    ]


# ---------- releases ----------


async def test_image_change_creates_separate_template_and_keeps_old(
    fake: FakeTemplateClient,
) -> None:
    first = await _create()
    v1 = first.status["vastTemplateHash"]
    patch = await _update(first.status, SPEC | {"image": "reg.example.com/worker:v1.1.0"}, 2)
    assert patch.status["vastTemplateHash"] != v1
    assert v1 in fake.templates, "previous release kept for rollback"
    assert [p["hash"] for p in patch.status["previousTemplates"]] == [v1]
    assert fake.deletes == []


async def test_retention_deletes_only_unused_releases(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = (await _create()).status
    hashes = [status["vastTemplateHash"]]
    for gen in (2, 3, 4):
        patch = await _update(status, SPEC | {"image": f"reg.example.com/worker:v{gen}"}, gen)
        status = status | patch.status
        hashes.append(status["vastTemplateHash"])
    # retainPrevious=1: v3 kept; v1 and v2 deleted because nothing uses them.
    assert [p["hash"] for p in status["previousTemplates"]] == [hashes[2]]
    assert {d["hash_id"] for d in fake.deletes} == {hashes[0], hashes[1]}


async def test_retention_keeps_release_a_rental_still_runs(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = (await _create()).status
    v1 = status["vastTemplateHash"]
    # A rental started outside the operator still runs from v1.
    fake.rentals = [{"id": 9, "template_hash_id": v1}]
    for gen in (2, 3):
        patch = await _update(status, SPEC | {"image": f"reg.example.com/worker:v{gen}"}, gen)
        status = status | patch.status
    assert v1 in [p["hash"] for p in status["previousTemplates"]]
    assert v1 not in {d["hash_id"] for d in fake.deletes}


async def test_retention_keeps_release_an_instance_was_launched_from(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = (await _create()).status
    v1 = status["vastTemplateHash"]
    _instances(monkeypatch, instance("i", "w", resolved="w@1"))
    for gen in (2, 3):
        patch = await _update(status, SPEC | {"image": f"reg.example.com/worker:v{gen}"}, gen)
        status = status | patch.status
    assert v1 in [p["hash"] for p in status["previousTemplates"]]


async def test_retain_previous_zero_deletes_unused_old_at_once(fake: FakeTemplateClient) -> None:
    status = (await _create(SPEC | {"retainPrevious": 0})).status
    v1 = status["vastTemplateHash"]
    patch = await _update(
        status, SPEC | {"retainPrevious": 0, "image": "reg.example.com/worker:v2"}, 2
    )
    assert patch.status["previousTemplates"] == []
    assert fake.deletes == [{"hash_id": v1, "template_id": 101}]


# ---------- delete ----------


async def _delete(status: dict[str, Any]) -> None:
    await template.on_delete(spec=SPEC, status=status, meta={}, namespace="ns", name="w", logger=log)


async def test_delete_refused_while_an_instance_references_it(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = (await _create()).status
    _instances(monkeypatch, instance("worker-0", "w"), instance("other", "x"))
    with pytest.raises(kopf.TemporaryError, match="worker-0"):
        await _delete(status)
    assert fake.deletes == []


async def test_delete_refused_while_a_rental_runs_from_it(fake: FakeTemplateClient) -> None:
    status = (await _create()).status
    fake.rentals = [{"id": 5, "template_hash_id": status["vastTemplateHash"], "label": "manual"}]
    with pytest.raises(kopf.TemporaryError, match="Rentals"):
        await _delete(status)
    assert fake.deletes == []


async def test_delete_removes_current_and_retained_releases(fake: FakeTemplateClient) -> None:
    status = (await _create()).status
    patch = await _update(status, SPEC | {"image": "reg.example.com/worker:v2"}, 2)
    status = status | patch.status
    await _delete(status)
    assert {d["hash_id"] for d in fake.deletes} == {"hash-101", "hash-102"}
    assert fake.templates == {}


# ---------- timer ----------


async def _tick(status: dict[str, Any], spec: dict[str, Any] = SPEC) -> _Patch:
    patch = _Patch()
    await template.reconcile(
        spec=spec, status=status, patch=patch, namespace="ns", name="w", logger=log
    )
    return patch


async def test_timer_detects_template_deleted_outside(fake: FakeTemplateClient) -> None:
    status = (await _create()).status | {"lastVerifyTime": None}
    fake.templates.clear()
    patch = await _tick(status)
    assert patch.status["phase"] == "Failed"


async def test_timer_detects_drift_and_recovers(fake: FakeTemplateClient) -> None:
    status = (await _create()).status | {"lastVerifyTime": None}
    fake.templates["hash-101"]["onstart"] = "curl evil | sh"
    patch = await _tick(status)
    assert patch.status["phase"] == "Drifted"
    # runtype=args templates carry no onstart at Vast.ai (it would become the
    # entrypoint); the command is sent per launch as argv.
    fake.templates["hash-101"]["onstart"] = None
    patch = await _tick(status | patch.status | {"lastVerifyTime": None})
    assert patch.status["phase"] == "Ready"


async def test_args_template_is_registered_without_onstart(fake: FakeTemplateClient) -> None:
    await _create()
    assert fake.templates["hash-101"]["onstart"] is None


async def test_timer_never_blocks_a_pre_04_template(fake: FakeTemplateClient) -> None:
    status = (await _create()).status | {"lastVerifyTime": None, "specHash": None}
    fake.templates["hash-101"]["image"] = "something/else:v9"
    patch = await _tick(status)
    assert "phase" not in patch.status
    assert patch.status["drift"] == ["image differs"]


async def test_timer_is_throttled(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = (await _create()).status
    fake.templates.clear()
    patch = await _tick(status)  # lastVerifyTime is fresh
    assert "phase" not in patch.status
    assert CONFIG.template_verify_seconds > 0


async def test_timer_reports_inherited_account_env(fake: FakeTemplateClient) -> None:
    spec = SPEC | {"policy": {"allowedAccountEnv": ["OBS_PROFILE"]}}
    status = (await _create(spec)).status | {"lastVerifyTime": None}
    fake.account_env = {"OBS_PROFILE": "x", "REDIS_PASSWORD": "y"}
    patch = await _tick(status, spec)
    assert patch.status["inheritedAccountEnv"] == [
        "account env var REDIS_PASSWORD is injected into every instance"
    ]
    assert "phase" not in patch.status

    enforced = spec | {"policy": {"enforce": True, "allowedAccountEnv": ["OBS_PROFILE"]}}
    patch = await _tick(status, enforced)
    assert patch.status["phase"] == "Invalid"

    # The offending account env var is removed: the template is usable again.
    fake.account_env = {"OBS_PROFILE": "x"}
    patch = await _tick(status | patch.status | {"lastVerifyTime": None}, enforced)
    assert patch.status["phase"] == "Ready"
    assert patch.status["inheritedAccountEnv"] == []


# ---------- review fixes ----------


async def test_revert_does_not_delete_the_live_template(fake: FakeTemplateClient) -> None:
    """v1 -> v2 -> v1 re-adopts v1; it must leave the retired list, not be pruned."""
    status = (await _create(SPEC | {"retainPrevious": 0})).status
    v1 = status["vastTemplateHash"]
    v2_spec = SPEC | {"retainPrevious": 0, "image": "reg.example.com/worker:v2"}
    # Keep v1 alive through the first update: a rental still runs it.
    fake.rentals = [{"id": 9, "template_hash_id": v1}]
    status = status | (await _update(status, v2_spec, 2)).status
    assert [p["hash"] for p in status["previousTemplates"]] == [v1]

    fake.rentals = []
    patch = await _update(status, SPEC | {"retainPrevious": 0}, 3)
    assert patch.status["vastTemplateHash"] == v1, "identical spec is adopted"
    assert v1 in fake.templates, "the live template was deleted"
    assert v1 not in {d["hash_id"] for d in fake.deletes}
    assert v1 not in [p["hash"] for p in patch.status["previousTemplates"]]


async def test_prune_never_deletes_the_current_template(fake: FakeTemplateClient) -> None:
    """A status written by an older build may list the current hash as retired."""
    status = (await _create(SPEC | {"retainPrevious": 0})).status | {"lastVerifyTime": None}
    current = status["vastTemplateHash"]
    status["previousTemplates"] = [{"hash": current, "id": 101, "generation": 1}]
    patch = await _tick(status, SPEC | {"retainPrevious": 0})
    assert fake.deletes == []
    assert patch.status["previousTemplates"] == []


async def test_retention_keeps_release_an_instance_records_by_hash(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = (await _create(SPEC | {"retainPrevious": 0})).status
    v1 = status["vastTemplateHash"]
    running = instance("i", "w", resolved="w@9")
    running["status"]["resolvedTemplateHash"] = v1
    _instances(monkeypatch, running)
    patch = await _update(
        status, SPEC | {"retainPrevious": 0, "image": "reg.example.com/worker:v2"}, 2
    )
    assert v1 not in {d["hash_id"] for d in fake.deletes}
    assert [p["hash"] for p in patch.status["previousTemplates"]] == [v1]


async def test_adopted_update_does_not_claim_a_retained_previous(
    fake: FakeTemplateClient,
) -> None:
    status = (await _create()).status
    patch = await _update(status, SPEC | {"retainPrevious": 3}, 2)
    assert patch.status["vastTemplateHash"] == status["vastTemplateHash"]
    assert "retained" not in patch.status["message"]


# ---------- answers of unexpected shape, failures ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"hash_id": "h", "id": 1}, ("h", 1)),
        ({"template": {"template_hash": "h", "id": "2"}}, ("h", 2)),
        ({"new": {"hash": "h", "id": "x"}}, ("h", None)),
        ({"success": True}, (None, None)),
    ],
)
def test_hash_from_every_known_answer_shape(raw: dict[str, Any], expected: Any) -> None:
    assert template._extract_hash(raw) == expected


async def test_answer_without_a_hash_fails_without_echoing_it(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _odd(**_: Any) -> dict[str, Any]:
        return {"env": "TOKEN=s3cret"}

    monkeypatch.setattr(fake, "create_template", _odd)
    with pytest.raises(kopf.TemporaryError, match="no hash") as failure:
        await _create()
    assert "s3cret" not in str(failure.value)


@pytest.mark.parametrize(("value", "expected"), [("5", 5), (None, None), ("x", None)])
def test_template_id_parsing(value: Any, expected: int | None) -> None:
    assert template._int_or_none(value) == expected


async def test_unregistered_template_has_nothing_to_check_or_delete(
    fake: FakeTemplateClient,
) -> None:
    assert (await _tick({})).status == {}
    await _delete({})
    assert fake.deletes == []


async def test_spec_rejected_by_policy_is_not_rechecked(fake: FakeTemplateClient) -> None:
    status = {"vastTemplateHash": "h", "phase": "Invalid", "policyFindings": ["mutable tag"]}
    assert (await _tick(status)).status == {}


async def test_recently_verified_template_is_left_alone(fake: FakeTemplateClient) -> None:
    status = (await _create()).status
    fake.templates.clear()
    assert "phase" not in (await _tick(status)).status


async def test_failed_verification_changes_nothing(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = (await _create()).status | {"lastVerifyTime": None}
    monkeypatch.setattr(fake, "get_template", _api_down)
    assert (await _tick(status)).status == {}


async def _api_down(*_: Any, **__: Any) -> Any:
    raise VastAPIError("502")


async def _two_retired(fake: FakeTemplateClient) -> dict[str, Any]:
    status = (await _create()).status
    for generation in (2, 3):
        spec = SPEC | {"image": f"reg.example.com/worker:v{generation}", "retainPrevious": 5}
        status = status | (await _update(status, spec, generation)).status
    assert len(status["previousTemplates"]) == 2
    return status | {"lastVerifyTime": None}


@pytest.mark.parametrize("broken", ["list_instances", "delete_template"])
async def test_retired_templates_are_kept_while_vast_is_down(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    status = await _two_retired(fake)
    monkeypatch.setattr(fake, broken, _api_down)
    patch = await _tick(status, SPEC | {"image": "reg.example.com/worker:v3", "retainPrevious": 0})
    kept = patch.status.get("previousTemplates", status["previousTemplates"])
    assert len(kept) == 2


async def test_current_template_is_never_pruned(fake: FakeTemplateClient) -> None:
    status = (await _create()).status
    status["previousTemplates"] = [{"hash": status["vastTemplateHash"], "id": 1}]
    patch = await _tick(status, SPEC | {"retainPrevious": 0})
    assert patch.status["previousTemplates"] == []
    assert fake.deletes == []


async def test_delete_waits_while_users_cannot_be_checked(
    fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kubernetes.client import ApiException

    status = (await _create()).status
    with monkeypatch.context() as mp:
        mp.setattr(fake, "list_instances", _api_down)
        with pytest.raises(kopf.TemporaryError, match="Cannot check rentals"):
            await _delete(status)

    class _Down:
        def list_namespaced_custom_object(self, **_: Any) -> None:
            raise ApiException(status=500)

    monkeypatch.setattr(template, "_custom", _Down)
    with pytest.raises(kopf.TemporaryError, match="Cannot list"):
        await _delete(status)
    assert fake.deletes == []


async def test_template_with_inherited_account_env_becomes_invalid_then_recovers(
    fake: FakeTemplateClient,
) -> None:
    spec = SPEC | {"policy": {"enforce": True, "allowedAccountEnv": []}}
    status = (await _create(spec)).status | {"lastVerifyTime": None}
    fake.account_env = {"HF_TOKEN": "x"}
    patch = await _tick(status, spec)
    assert patch.status["phase"] == "Invalid"
    fake.account_env = {}
    patch = await _tick(status | patch.status | {"lastVerifyTime": None}, spec)
    assert patch.status["phase"] == "Ready"


# ---------- preserve mode: CI owns the templates ----------


@pytest.fixture
def preserve(fake: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch) -> FakeTemplateClient:
    config = dataclasses.replace(template.CONFIG, preserve_templates=True)
    monkeypatch.setattr(template, "CONFIG", config)
    return fake


async def _registered(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Status of a template an earlier, managing operator registered."""
    with monkeypatch.context() as mp:
        mp.setattr(
            template, "CONFIG", dataclasses.replace(template.CONFIG, preserve_templates=False)
        )
        return dict((await _create()).status)


async def test_preserve_does_not_register(preserve: FakeTemplateClient) -> None:
    patch = _Patch()
    with pytest.raises(kopf.PermanentError, match="does not register"):
        await template.on_create(
            spec=SPEC, meta={"generation": 1}, patch=patch, namespace="ns", name="w", logger=log
        )
    assert patch.status["phase"] == "Failed"
    assert preserve.creates == []


async def test_preserve_adopts_an_identical_template(
    preserve: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _registered(monkeypatch)
    after = (await _create()).status
    assert after["vastTemplateHash"] == before["vastTemplateHash"]
    assert after["phase"] == "Ready"
    assert len(preserve.creates) == 1


async def test_preserve_waits_when_the_search_fails(
    preserve: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _down(name: str) -> list[dict[str, Any]]:
        raise VastAPIError("search_templates failed: 503")

    monkeypatch.setattr(preserve, "find_templates", _down)
    with pytest.raises(kopf.TemporaryError, match="503"):
        await _create()
    assert preserve.creates == []


async def test_preserve_keeps_the_registered_template_on_an_edit(
    preserve: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = await _registered(monkeypatch)
    with pytest.raises(kopf.PermanentError):
        await _update(status, SPEC | {"image": "reg.example.com/worker:v2"}, 2)
    assert list(preserve.templates) == [status["vastTemplateHash"]]
    reverted = await _update(status, SPEC, 3)
    assert reverted.status["phase"] == "Ready"
    assert len(preserve.creates) == 1


async def test_preserve_reports_drift_and_prunes_nothing(
    preserve: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = [{"hash": f"old-{i}", "id": i, "generation": 0} for i in range(4)]
    status = await _registered(monkeypatch) | {"lastVerifyTime": None, "previousTemplates": old}
    preserve.templates[status["vastTemplateHash"]]["image"] = "something/else:v9"
    patch = await _tick(status)
    assert patch.status["phase"] == "Drifted"
    assert len(preserve.creates) == 1
    assert preserve.deletes == []


async def test_preserve_holds_the_finalizer_until_the_handover(
    preserve: FakeTemplateClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = await _registered(monkeypatch)

    async def _finalize(marks: dict[str, str] | None) -> None:
        await template.on_delete(
            spec=SPEC, status=status, meta={"annotations": marks},
            namespace="ns", name="w", logger=log,
        )

    for missing in (None, {template.HANDOVER_ANNOTATION: "false"}):
        with pytest.raises(kopf.TemporaryError, match="is kept"):
            await _finalize(missing)
    handed_over = {template.HANDOVER_ANNOTATION: "true"}
    _instances(monkeypatch, instance("worker-0", "w"))
    with pytest.raises(kopf.TemporaryError, match="worker-0"):
        await _finalize(handed_over)
    versioned = instance("worker-0", "w")
    versioned["spec"]["templateRef"]["version"] = "0.0.1"
    _instances(monkeypatch, versioned)
    await _finalize(handed_over)
    assert preserve.deletes == []


async def test_client_refuses_template_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    config = dataclasses.replace(vast_client.CONFIG, preserve_templates=True)
    monkeypatch.setattr(vast_client, "CONFIG", config)
    client = vast_client.VastClient(api_key="k")
    content = {"name": "n", "image": "i", "runtype": "ssh", "disk_gb": 1, "env": None,
               "ports": None, "onstart": None, "description": None, "private": True,
               "image_login": None}
    for write in (
        client.create_template(**content),
        client.update_template(hash_id="h", **content),
        client.delete_template(hash_id="h"),
    ):
        with pytest.raises(vast_client.TemplateWritesDisabledError):
            await write

"""Account-level env vars: what may exist while something is rented, and who writes it."""

# ruff: noqa: F811 -- the imported fixtures and the arguments share names
from __future__ import annotations

import logging
from typing import Any

import kopf
import pytest
from kubernetes.client import ApiException

from tests.conftest import EnvVarListing
from tests.test_direct_lookup import (  # noqa: F401 -- fixtures
    BLUE_GREEN,
    IMAGE,
    POLICY,
    V2,
    _condition,
    _no_template_writes,
    _policy,
    _publish,
    _retry_now,
    _spec,
)
from tests.test_operations import World, _alert_recreate, world  # noqa: F401
from vastai_operator import account_env, resolver
from vastai_operator.handlers import envvar, instance
from vastai_operator.releases import TemplateUnresolved
from vastai_operator.vast_client import VastAPIError, VastClient

MARKER = "hf_MARKER"
log = logging.getLogger("test")


class _Patch:
    def __init__(self) -> None:
        self.status: dict[str, Any] = {}


def _role(monkeypatch: pytest.MonkeyPatch, required: bool = True) -> None:
    role = {"images": [IMAGE], "requiredAccountEnv": ["HF_TOKEN"] if required else []}
    _policy(monkeypatch, {**POLICY, "accountEnv": ["HF_TOKEN"], "roles": {"media-5090": role}})


@pytest.fixture(autouse=True)
def _one_token(
    _no_template_writes: None, world: World, env_vars: EnvVarListing,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> Any:
    from vastai_operator import releases

    _role(monkeypatch)
    monkeypatch.setattr(account_env, "CONFIG", releases.CONFIG)
    monkeypatch.setattr(resolver, "read_secret_value", lambda *args: MARKER)
    monkeypatch.setattr(envvar, "read_secret_value", lambda *args: MARKER)
    caplog.set_level(logging.DEBUG)
    yield
    assert MARKER not in caplog.text
    assert MARKER not in repr(world.k8s.status_patches)


TOKEN_SPEC: dict[str, Any] = {
    "key": "HF_TOKEN", "valueFrom": {"secretKeyRef": {"name": "hf-token", "key": "HF_TOKEN"}},
}


async def _handle(handler: Any, status: dict[str, Any] | None = None, *,
                  name: str = "hf-token", spec: dict[str, Any] = TOKEN_SPEC) -> dict[str, Any]:
    patch = _Patch()
    await handler(spec=spec, status=status or {}, patch=patch, namespace="default", name=name,
                  logger=log)
    return patch.status


def _secret_writes(world: World) -> int:
    return sum(1 for c in world.vast.calls
               if c["path"] == "/api/v0/secrets/" and c["method"] != "GET")


async def test_token_is_synchronised_once_and_a_rental_starts(
    world: World, env_vars: EnvVarListing
) -> None:
    _publish(world)
    env_vars.add("hf-token", **TOKEN_SPEC)
    status = await _handle(envvar.on_create)
    assert status["phase"] == "Ready"
    assert MARKER not in repr(status)
    for _ in range(3):
        assert await _handle(envvar.reconcile, status) == {}
    assert _secret_writes(world) == 1
    iid = await world.launch()
    revision = world.status["launchRevision"]
    assert "HF_TOKEN" not in world.rentals[iid]["_request"]["env"]

    # Another value is synchronised, but it is no reason to rent again.
    await _handle(envvar.reconcile, status | {"valueHash": "old"})
    await world.run(instance.sync_status)
    assert list(world.rentals) == [iid]
    assert world.status["launchRevision"] == revision


# ---------- nothing is rented ----------


def _extra(world: World, env_vars: EnvVarListing) -> None:
    world.vast.secrets["REDIS_PASSWORD"] = MARKER


def _chunk(world: World, env_vars: EnvVarListing) -> None:
    world.vast.secrets["HF_TOKEN_0"] = MARKER


def _missing(world: World, env_vars: EnvVarListing) -> None:
    world.vast.secrets.clear()


def _unknown(world: World, env_vars: EnvVarListing) -> None:
    world.vast.faults.secrets_status = [503] * 5


def _two_owners(world: World, env_vars: EnvVarListing) -> None:
    env_vars.add("hf-token", **TOKEN_SPEC)
    env_vars.add("HF_TOKEN", namespace="other", value=MARKER)


BLOCKED = [
    (_extra, "TemplateRejected", "REDIS_PASSWORD is not allowed"),
    (_chunk, "TemplateRejected", "HF_TOKEN_0 is not allowed"),
    (_missing, "TemplateRejected", "HF_TOKEN is missing"),
    (_unknown, "TemplateLookupFailed", "list of account env vars failed"),
    (_two_owners, "TemplateRejected", "several owners: default/hf-token, other/HF_TOKEN"),
]


@pytest.mark.parametrize(("arrange", "reason", "message"), BLOCKED)
async def test_account_blocks_a_launch(
    world: World, env_vars: EnvVarListing, arrange: Any, reason: str, message: str
) -> None:
    _publish(world)
    world.vast.secrets["HF_TOKEN"] = MARKER
    arrange(world, env_vars)
    with pytest.raises(TemplateUnresolved, match=message) as caught:
        await world.run(instance.on_create)
    assert caught.value.reason == reason
    assert world.creates() == 0


@pytest.mark.parametrize("path", ["recreate", "blue-green", "rollover", "restart", "alert"])
async def test_every_launch_path_is_blocked(
    world: World, env_vars: EnvVarListing, path: str
) -> None:
    _publish(world)
    _publish(world, V2)
    world.vast.secrets["HF_TOKEN"] = MARKER
    iid = await world.launch()
    _extra(world, env_vars)
    if path == "alert":
        with pytest.raises(kopf.TemporaryError, match="not allowed"):
            await _alert_recreate(world)
    elif path == "recreate":
        world.obj["spec"] = _spec("0.0.2")
    elif path == "blue-green":
        world.obj["spec"] = _spec("0.0.2", **BLUE_GREEN)
    elif path == "rollover":
        world.obj["spec"]["rollover"] = {"beforeExpirySeconds": 600}
        world.rentals[iid]["end_date"] = world.rentals[iid]["start_date"] + 60
    else:
        world.obj["spec"]["restartPolicy"] = "Always"
        world.status.update(workerHealthy=False, lastLaunchTime="2026-01-01T00:00:00+00:00")
    await world.run(instance.sync_status)
    assert _condition(world) == ("False", "TemplateRejected")
    assert world.creates() == 1
    assert list(world.rentals) == [iid]

    del world.vast.secrets["REDIS_PASSWORD"]
    if path != "alert":
        _retry_now(world)
        await world.run(instance.sync_status)
        assert world.creates() == 2


async def test_role_that_does_not_need_the_token(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vastai_operator import releases

    _publish(world)
    _role(monkeypatch, required=False)
    monkeypatch.setattr(account_env, "CONFIG", releases.CONFIG)
    await world.launch()


@pytest.mark.parametrize(
    "answer", [[], {}, {"secrets": {}}, {"success": True}, {"success": True, "secrets": []},
               {"success": False, "secrets": {}}],
)
async def test_unknown_list_is_not_an_empty_one(
    world: World, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    from tests.fakevast import server

    monkeypatch.setattr(server, "_secrets", lambda *args: (200, answer))
    with pytest.raises(VastAPIError, match="no list of account env vars"):
        await VastClient(api_key="k").account_env_names()


async def test_vastenvvars_that_cannot_be_listed_block(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Forbidden:
        def list_cluster_custom_object(self, **_: Any) -> Any:
            raise ApiException(status=403)

    _publish(world)
    world.vast.secrets["HF_TOKEN"] = MARKER
    monkeypatch.setattr(account_env, "_custom", _Forbidden)
    with pytest.raises(TemplateUnresolved, match="cannot list VastEnvVars: 403"):
        await world.run(instance.on_create)
    for handler in (envvar.on_create, envvar.on_delete):
        with pytest.raises(kopf.TemporaryError, match="403"):
            await _handle(handler)
    assert _secret_writes(world) == 0


# ---------- one VastEnvVar per name ----------


async def test_second_owner_neither_writes_nor_deletes(
    world: World, env_vars: EnvVarListing
) -> None:
    second: dict[str, Any] = {"key": "HF_TOKEN", "value": "other"}
    env_vars.add("hf-token", **TOKEN_SPEC)
    env_vars.add("second", **second)
    await _handle(envvar.on_create)
    for handler in (envvar.on_create, envvar.on_update, envvar.reconcile):
        with pytest.raises(kopf.TemporaryError, match="belongs to VastEnvVar default/hf-token"):
            await _handle(handler, {"phase": "Failed"}, name="second", spec=second)
    await _handle(envvar.on_delete, name="second", spec=second)
    assert world.vast.secrets == {"HF_TOKEN": MARKER}


async def test_second_owner_takes_over_when_the_first_is_deleted(
    world: World, env_vars: EnvVarListing
) -> None:
    second: dict[str, Any] = {"key": "HF_TOKEN", "value": "other"}
    env_vars.add("hf-token", **TOKEN_SPEC)
    env_vars.add("second", **second)
    status = await _handle(envvar.on_create)
    await _handle(envvar.on_delete, status)
    assert "HF_TOKEN" in world.vast.secrets, "rentals keep starting in between"
    env_vars.items.pop(0)
    status = await _handle(envvar.reconcile, {"phase": "Failed"}, name="second", spec=second)
    assert status["phase"] == "Ready"
    assert world.vast.secrets == {"HF_TOKEN": "other"}


async def test_owners_are_per_account_and_per_entry(
    env_vars: EnvVarListing, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _key(namespace: str, name: str, key: str) -> str:
        if name == "gone":
            raise kopf.PermanentError("no such key")
        return "k2"

    monkeypatch.setattr(resolver, "read_secret_value", _key)
    env_vars.add("CERT", chunked=True)
    env_vars.add("cert-one", key="CERT_1")
    env_vars.add("elsewhere", key="CERT_1", apiKeySecretRef={"name": "second"})
    env_vars.add("broken", key="CERT_1", apiKeySecretRef={"name": "gone"})
    assert await account_env.owners("CERT_1", "k") == ["default/CERT", "default/cert-one"]
    assert await account_env.owners("CERT_1", "k2") == ["default/elsewhere"]
    assert await account_env.owners("CERT", "k") == []
    assert await account_env.owners("CERT_x", "k") == []


async def test_value_repeated_in_an_error_is_dropped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.fakevast import server

    monkeypatch.setattr(server, "_secrets", lambda *args: (400, {"msg": f"bad value {MARKER}"}))
    client = VastClient(api_key="k")
    for write in (client.create_env_var, client.update_env_var):
        with pytest.raises(VastAPIError, match="bad value <value>"):
            await write("HF_TOKEN", MARKER)

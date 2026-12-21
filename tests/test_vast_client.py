"""Unit tests for VastClient wrapper."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from vastai_operator import leadership
from vastai_operator.leadership import NotLeaderError
from vastai_operator.vast_client import (
    InstanceState,
    Offer,
    OfferFilters,
    VastAPIError,
    VastClient,
)


async def test_search_offers_sorts_by_price() -> None:
    client = VastClient(api_key="test", owner_uid="uid-1")
    client._sdk.search_response = [  # type: ignore[attr-defined]
        {"id": 1, "gpu_name": "RTX_4090", "num_gpus": 1, "dph_total": 0.50, "disk_space": 64, "inet_down": 200},
        {"id": 2, "gpu_name": "RTX_4090", "num_gpus": 1, "dph_total": 0.25, "disk_space": 64, "inet_down": 200},
    ]
    offers = await client.search_offers(
        OfferFilters(gpu_names=("RTX_4090",), min_disk_gb=64, max_price_per_hour=1.0)
    )
    assert [o.id for o in offers] == [2, 1]
    assert offers[0].dph_total == 0.25


async def test_search_offers_builds_query() -> None:
    client = VastClient(api_key="test", owner_uid="uid-1")
    await client.search_offers(
        OfferFilters(
            gpu_names=("H100",),
            num_gpus=2,
            min_disk_gb=128,
            min_download_mbps=500,
            max_price_per_hour=3.0,
        )
    )
    call = client._sdk.search_offers_calls[0]  # type: ignore[attr-defined]
    q = call["query"]
    assert "gpu_name=H100" in q
    assert "num_gpus=2" in q
    assert "disk_space>=128" in q
    assert "inet_down>=500" in q
    assert "dph_total<=3.0" in q
    assert call["type"] == "on-demand"


async def test_create_instance_returns_id_from_new_contract() -> None:
    client = VastClient(api_key="test", owner_uid="uid-1")
    client._sdk.create_response = {"new_contract": 99, "success": True}  # type: ignore[attr-defined]
    instance_id = await client.create_instance(
        offer_id=1,
        image="ubuntu:22.04",
        disk_gb=32,
        env={"FOO": "bar"},
        onstart="echo hi",
        ssh_key=None,
    )
    assert instance_id == 99


async def test_create_instance_raises_when_no_id() -> None:
    client = VastClient(api_key="test", owner_uid="uid-1")
    client._sdk.create_response = {"error": "no gpu"}  # type: ignore[attr-defined]
    with pytest.raises(VastAPIError):
        await client.create_instance(
            offer_id=1,
            image="ubuntu:22.04",
            disk_gb=32,
            env=None,
            onstart=None,
            ssh_key=None,
        )


async def test_get_instance_handles_not_found() -> None:
    client = VastClient(api_key="test", owner_uid="uid-1")

    def _raise(**_: object) -> None:
        raise Exception("404 not found")

    client._sdk.show_instance = _raise  # type: ignore[attr-defined]
    state = await client.get_instance(123)
    assert state is None


async def test_get_instance_parses_state() -> None:
    client = VastClient(api_key="test", owner_uid="uid-1")
    client._sdk.show_response = {  # type: ignore[attr-defined]
        "id": 7,
        "actual_status": "running",
        "public_ipaddr": "1.2.3.4",
        "ssh_port": 2222,
        "dph_total": 0.42,
    }
    state = await client.get_instance(7)
    assert state is not None
    assert state.public_ip == "1.2.3.4"
    assert state.ssh_port == 2222
    assert state.dph_total == 0.42


def test_offer_from_api_coerces_types() -> None:
    o = Offer.from_api({"id": "5", "gpu_name": "RTX_4090", "num_gpus": "2", "dph_total": "0.3"})
    assert o.id == 5
    assert o.num_gpus == 2
    assert o.dph_total == 0.3


def test_empty_api_key_rejected() -> None:
    with pytest.raises(VastAPIError):
        VastClient(api_key="")


# ---------- every call reports its failure without the API key ----------

KEY_URL = "https://console.vast.ai/api/v0/x/?api_key=SECRET"
TEMPLATE: dict[str, Any] = {
    "name": "t", "image": "i", "runtype": "ssh", "disk_gb": 1, "env": None, "ports": None,
    "onstart": None, "description": None, "private": True, "image_login": None,
}
CREATE: dict[str, Any] = {
    "offer_id": 1, "image": "i", "disk_gb": 1, "env": None, "onstart": None, "ssh_key": None,
}
WRITES: list[tuple[str, str, dict[str, Any]]] = [
    ("create_instance", "create_instance", CREATE),
    ("create_template", "create_template", TEMPLATE),
    ("update_template", "update_template", {**TEMPLATE, "hash_id": "h"}),
    ("delete_template", "delete_template", {"hash_id": "h"}),
    ("create_env_var", "create_env_var", {"name": "A", "value": "v"}),
    ("update_env_var", "update_env_var", {"name": "A", "value": "v"}),
    ("delete_env_var", "delete_env_var", {"name": "A"}),
    ("destroy_instance", "destroy_instance", {"instance_id": 7}),
]
READS: list[tuple[str, str, dict[str, Any]]] = [
    ("search_offers", "search_offers", {"filters": OfferFilters()}),
    ("get_instance", "show_instance", {"instance_id": 7}),
    ("list_instances", "show_instances", {}),
    ("get_template", "search_templates", {"hash_id": "h"}),
    ("find_templates", "search_templates", {"name": "n"}),
    ("list_env_vars", "show_env_vars", {}),
]


def _broken_client(sdk_method: str, error: Exception) -> VastClient:
    client = VastClient(api_key="SECRET", owner_uid="uid-1")

    def _raise(*_: Any, **__: Any) -> None:
        raise error

    for sdk in (client._sdk, client._sdk_once):
        setattr(sdk, sdk_method, _raise)
    return client


@pytest.mark.parametrize(("method", "sdk_method", "kwargs"), WRITES + READS)
async def test_api_failure_is_reported_without_the_key(
    method: str, sdk_method: str, kwargs: dict[str, Any]
) -> None:
    client = _broken_client(sdk_method, RuntimeError(f"500 Server Error for url: {KEY_URL}"))
    with pytest.raises(VastAPIError, match="failed") as failure:
        await getattr(client, method)(**kwargs)
    assert "SECRET" not in str(failure.value)


@pytest.mark.parametrize(("method", "sdk_method", "kwargs"), WRITES)
async def test_lost_lease_is_not_reported_as_an_api_failure(
    monkeypatch: pytest.MonkeyPatch, method: str, sdk_method: str, kwargs: dict[str, Any]
) -> None:
    """A VastAPIError could be read as "refused, nothing happened"."""
    client = _broken_client(sdk_method, AssertionError("must not be sent"))

    def _lost() -> None:
        raise NotLeaderError("lease is held by other")

    monkeypatch.setattr(leadership, "guard", _lost)
    with pytest.raises(NotLeaderError):
        await getattr(client, method)(**kwargs)


@pytest.mark.parametrize("method", ["delete_template", "delete_env_var", "destroy_instance"])
async def test_deleting_what_is_gone_succeeds(method: str) -> None:
    client = _broken_client(method, RuntimeError("404 Client Error: Not Found"))
    kwargs = {m: k for m, _, k in WRITES}[method]
    await getattr(client, method)(**kwargs)


async def test_delete_template_prefers_the_id_and_needs_one() -> None:
    client = VastClient(api_key="k")
    sent: dict[str, Any] = {}
    client._sdk.delete_template = lambda **kw: sent.update(kw)  # type: ignore[attr-defined]
    await client.delete_template(hash_id="h", template_id=5)
    assert sent == {"template_id": 5}
    with pytest.raises(VastAPIError, match="requires"):
        await client.delete_template()


async def test_optional_create_fields_reach_the_sdk() -> None:
    client = VastClient(api_key="k")
    sent: dict[str, Any] = {}
    client._sdk_once.create_instance = lambda **kw: sent.update(kw) or 42  # type: ignore[attr-defined]
    assert await client.create_instance(
        **{**CREATE, "ssh_key": "ssh-ed25519 A"}, bid_price_per_hour=0.2, template_hash_id="h",
        label="l",
    ) == 42
    assert sent["price"] == 0.2
    assert sent["template_hash"] == "h"
    assert sent["label"] == "l"
    assert sent["extra"] == {"ssh_key": "ssh-ed25519 A"}


@pytest.mark.parametrize(
    ("raw", "found"),
    [(None, False), ([], False), ([None], False), ([{"id": 7}], True), ({"id": 7}, True)],
)
async def test_show_instance_answer_shapes(raw: Any, found: bool) -> None:
    client = VastClient(api_key="k")
    client._sdk.show_instance = lambda **_: raw  # type: ignore[attr-defined]
    state = await client.get_instance(7)
    assert (state is not None) is found
    if state is not None:
        assert (state.id, state.status) == (7, "unknown")


@pytest.mark.parametrize(
    ("raw", "ports"),
    [
        (None, None),
        ({"x/tcp": [{"HostPort": "1"}]}, None),
        ({"80/tcp": None, "81/tcp": [{}], "82/tcp": [{"HostPort": "no"}]}, None),
        ({"80/tcp": [{"HostPort": "4000"}, {"HostPort": "4001"}]}, {80: 4000}),
    ],
)
def test_port_map_shapes(raw: Any, ports: dict[int, int] | None) -> None:
    assert InstanceState._parse_ports(raw) == ports


@pytest.mark.parametrize(
    ("raw", "count"), [(None, 0), ({"offers": [{}, {}]}, 2), ({"id": 1}, 1), ([{}], 1)]
)
def test_offer_list_shapes(raw: Any, count: int) -> None:
    assert len(VastClient._as_list(raw)) == count


def test_bad_machine_ids_are_dropped() -> None:
    offer = Offer.from_api({"id": 1, "machine_id": "n/a", "host_id": "9"})
    assert (offer.machine_id, offer.host_id) == (None, 9)


async def test_template_lookups_ignore_other_rows() -> None:
    client = VastClient(api_key="k")
    rows = ["junk", {"hash_id": "other", "name": "other"}, {"hash_id": "h", "name": "n"}]
    client._sdk.search_templates = lambda **_: rows  # type: ignore[attr-defined]
    assert (await client.get_template("h") or {})["name"] == "n"
    assert await client.get_template("missing") is None
    assert [r["hash_id"] for r in await client.find_templates("n")] == ["h"]


@pytest.mark.parametrize("login", [None, "reg.io u p"])
async def test_unexpected_template_answer(login: str | None) -> None:
    client = VastClient(api_key="k")

    class _Http:
        def post(self, *_: Any, **__: Any) -> Any:
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: ["?"])

    client._sdk_once.client = _Http()  # type: ignore[attr-defined]
    client._sdk_once.create_template = lambda **_: ["?"]  # type: ignore[attr-defined]
    with pytest.raises(VastAPIError, match="unexpected shape"):
        await client.create_template(**{**TEMPLATE, "image_login": login})


async def test_update_template_optional_fields() -> None:
    client = VastClient(api_key="k")
    sent: dict[str, Any] = {}
    client._sdk.update_template = lambda **kw: sent.update(kw)  # type: ignore[attr-defined]
    await client.update_template(hash_id="h", **{
        **TEMPLATE, "env": {"A": "1"}, "onstart": "run", "description": "d",
        "image_login": "reg.io u p"})
    assert sent["docker_login_repo"] == "reg.io"
    assert (sent["onstart_cmd"], sent["desc"]) == ("run", "d")
    assert "A=1" in sent["env"]

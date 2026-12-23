"""VastClient over the real ``vastai`` SDK against the in-process fake API.

Everything else in the suite stubs the SDK, so these are the only tests that
see what actually goes over the wire: the create payload's fields (no null
image or onstart, env exactly as the template), and how many requests a
create sends when the answer is slow.
"""

from __future__ import annotations

import importlib
import logging
import sys
from collections.abc import Iterator
from typing import Any

import pytest

from tests.fakevast.server import FakeVast, serve
from vastai_operator import vast_client
from vastai_operator.vast_client import OfferFilters, VastAPIError, VastClient


def _real_vastai() -> Any:
    stub = sys.modules.pop("vastai")
    try:
        importlib.import_module("vastai")
        return sys.modules["vastai"]
    finally:
        sys.modules["vastai"] = stub


REAL = _real_vastai()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeVast]:
    world = FakeVast()
    server = serve(world, "127.0.0.1", 0)
    monkeypatch.setenv("VAST_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(vast_client, "VastAI", _sdk_with_url(server.server_address[1]))
    world.add_offer({"id": 1, "dph_total": 0.2})
    world.add_offer({"id": 2, "dph_total": 0.3})
    yield world
    server.shutdown()
    world.reset()


def _sdk_with_url(port: int) -> Any:
    # The SDK reads VAST_URL at import time; pass the URL explicitly instead.
    def factory(**kwargs: Any) -> Any:
        kwargs.setdefault("server_url", f"http://127.0.0.1:{port}")
        return REAL.VastAI(**kwargs)

    return factory


def _asks(world: FakeVast) -> list[dict[str, Any]]:
    return [
        c for c in world.calls if c["method"] == "PUT" and c["path"].startswith("/api/v0/asks/")
    ]


async def test_create_payload_matches_template(fake: FakeVast) -> None:
    client = VastClient(api_key="k", owner_uid="uid-1")
    iid = await client.create_instance(
        offer_id=1,
        image="reg.example.com/w:v1",
        disk_gb=64,
        env={"ROLE": "onnx", "LAUNCH_ID": "abc"},
        onstart="/app/start.sh",
        ssh_key=None,
        runtype="args",
        template_hash_id="tmplhash",
    )
    body = _asks(fake)[0]["body"]
    assert iid == 1000
    assert body["image"] == "reg.example.com/w:v1"
    # runtype=args: the command travels as argv only; onstart stays null.
    assert body["onstart"] is None
    assert body["args"] == ["sh", "-c", "/app/start.sh"]
    assert body["template_hash_id"] == "tmplhash"
    assert body["disk"] == 64
    assert body["env"] == {"ROLE": "onnx", "LAUNCH_ID": "abc"}
    # A null image overrides the template on the host.
    assert all(body.get(k) is not None for k in ("image", "env"))


async def test_template_round_trip_has_no_drift(fake: FakeVast) -> None:
    from vastai_operator.template_policy import drift, normalize_readback, normalize_request

    kwargs = {
        "name": "w",
        "image": "reg.example.com/w:v1",
        "runtype": "args",
        "disk_gb": 64,
        "env": {"ROLE": "onnx", "PORT": "8080"},
        "ports": [8080],
        "onstart": "/app/start.sh",
        "description": "d",
        "private": True,
        "image_login": "reg.example.com robot pw",
    }
    client = VastClient(api_key="k", owner_uid="uid-1")
    raw = await client.create_template(**kwargs)
    row = await client.get_template(raw["template"]["hash_id"])
    assert row is not None
    assert drift(normalize_request(kwargs), normalize_readback(row)) == []
    assert [t["name"] for t in await client.find_templates("w")] == ["w"]
    assert await client.get_template("nope") is None


async def test_slow_create_is_sent_once(fake: FakeVast, monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK retries a timed-out PUT /asks/ -- that would rent twice."""
    real_client = REAL.api.client.VastClient
    monkeypatch.setattr(real_client, "__init__", _short_timeout(real_client.__init__))
    fake.faults.create_delay_seconds = 1.5
    fake.faults.create_delay_count = 5

    client = VastClient(api_key="k", owner_uid="uid-1")
    with pytest.raises(VastAPIError) as err:
        await client.create_instance(
            offer_id=1,
            image="w:v1",
            disk_gb=10,
            env=None,
            onstart=None,
            ssh_key=None,
            runtype="args",
        )
    assert err.value.status_code is None, "a timeout has no HTTP status: outcome unknown"
    assert not err.value.rejected
    assert len(_asks(fake)) == 1
    assert len(fake.instances) == 1, "the machine was rented even though the answer was lost"


async def test_server_error_on_create_is_not_retried(fake: FakeVast) -> None:
    fake.faults.create_status = [503, 503, 503]
    client = VastClient(api_key="k", owner_uid="uid-1")
    with pytest.raises(VastAPIError) as err:
        await client.create_instance(
            offer_id=1,
            image="w:v1",
            disk_gb=10,
            env=None,
            onstart=None,
            ssh_key=None,
            runtype="args",
        )
    assert err.value.status_code == 503
    assert len(_asks(fake)) == 1


async def test_reads_are_still_retried(fake: FakeVast) -> None:
    fake.faults.show_status = [503]
    client = VastClient(api_key="k", owner_uid="uid-1")
    await client.create_instance(
        offer_id=1,
        image="w:v1",
        disk_gb=10,
        env=None,
        onstart=None,
        ssh_key=None,
        runtype="args",
    )
    state = await client.get_instance(1000)
    assert state is not None and state.id == 1000


async def test_taken_offer_is_a_rejection(fake: FakeVast) -> None:
    client = VastClient(api_key="k", owner_uid="uid-1")
    await client.create_instance(
        offer_id=1, image="w:v1", disk_gb=10, env=None, onstart=None, ssh_key=None, runtype="args"
    )
    with pytest.raises(VastAPIError) as err:
        await client.create_instance(
            offer_id=1,
            image="w:v1",
            disk_gb=10,
            env=None,
            onstart=None,
            ssh_key=None,
            runtype="args",
        )
    assert err.value.status_code == 400 and err.value.rejected


async def test_destroy_missing_instance_is_quiet(fake: FakeVast) -> None:
    client = VastClient(api_key="k", owner_uid="uid-1")
    await client.destroy_instance(424242)
    assert await client.get_instance(424242) is None


async def test_list_instances_returns_labels_and_hashes(fake: FakeVast) -> None:
    client = VastClient(api_key="k", owner_uid="uid-1")
    await client.create_instance(
        offer_id=2, image="w:v1", disk_gb=10, env=None, onstart=None, ssh_key=None, runtype="args"
    )
    rows = await client.list_instances()
    assert [r["id"] for r in rows] == [1000]
    assert "template_hash_id" in rows[0] and "label" in rows[0]


async def test_args_runtype_command_line_starts(fake: FakeVast) -> None:
    """runtype=args + a multi-word onstart must reach docker as argv."""
    client = VastClient(api_key="k", owner_uid="uid-1")
    iid = await client.create_instance(
        offer_id=1,
        image="w:v1",
        disk_gb=10,
        env=None,
        onstart="python3 /healthserver.py",
        ssh_key=None,
        runtype="args",
    )
    state = await client.get_instance(iid)
    assert state is not None and state.container_error is None
    assert _asks(fake)[0]["body"]["args"] == ["sh", "-c", "python3 /healthserver.py"]


async def test_args_runtype_with_onstart_and_argv_still_fails(fake: FakeVast) -> None:
    """Control: the second live attempt -- args AND onstart -- also broke."""
    sdk = vast_client.VastAI(api_key="k")
    sdk.create_instance(
        id=1,
        image="w:v1",
        disk=10,
        runtype="args",
        onstart_cmd="python3 /healthserver.py",
        args=["sh", "-c", "python3 /healthserver.py"],
    )
    state = await VastClient(api_key="k", owner_uid="uid-1").get_instance(1000)
    assert state is not None and state.container_error is not None


async def test_args_runtype_template_onstart_is_cleared(fake: FakeVast) -> None:
    client = VastClient(api_key="k", owner_uid="uid-1")
    raw = await client.create_template(
        name="t",
        image="w:v1",
        runtype="args",
        disk_gb=10,
        env={},
        ports=[],
        onstart="python3 /healthserver.py",
        description=None,
        private=True,
        image_login=None,
    )
    iid = await client.create_instance(
        offer_id=1,
        image="w:v1",
        disk_gb=10,
        env=None,
        onstart="python3 /healthserver.py",
        ssh_key=None,
        runtype="args",
        template_hash_id=raw["template"]["hash_id"],
    )
    state = await client.get_instance(iid)
    assert state is not None and state.container_error is None


async def test_args_runtype_without_argv_fails_like_vast(fake: FakeVast) -> None:
    """Control: the request the operator used to send breaks the container."""
    sdk = vast_client.VastAI(api_key="k")
    sdk.create_instance(
        id=1, image="w:v1", disk=10, runtype="args", onstart_cmd="python3 /healthserver.py"
    )
    state = await VastClient(api_key="k", owner_uid="uid-1").get_instance(1000)
    assert state is not None
    assert state.status == "created"
    assert state.container_error is not None
    assert "no such file or directory" in state.container_error


async def test_ssh_runtype_sends_no_args(fake: FakeVast) -> None:
    client = VastClient(api_key="k", owner_uid="uid-1")
    await client.create_instance(
        offer_id=1,
        image="w:v1",
        disk_gb=10,
        env=None,
        onstart="echo hi && sleep 5",
        ssh_key=None,
        runtype="ssh",
    )
    body = _asks(fake)[0]["body"]
    assert "args" not in body or body["args"] is None
    assert body["onstart"] == "echo hi && sleep 5"


def _short_timeout(init: Any) -> Any:
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        self.timeout = 0.5

    return wrapped


def test_plain_sdk_would_rent_three_times(fake: FakeVast, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control for test_slow_create_is_sent_once: the SDK's own default retries."""
    real_client = REAL.api.client.VastClient
    monkeypatch.setattr(real_client, "__init__", _short_timeout(real_client.__init__))
    fake.faults.create_delay_seconds = 1.5
    fake.faults.create_delay_count = 5
    fake.add_offer({"id": 3, "dph_total": 0.1, "machine_id": 3})

    sdk = vast_client.VastAI(api_key="k")
    # The first PUT rents the machine; its answer times out. The retry finds
    # the offer taken and gets a 400, which is what the caller sees: a
    # "rejection" for a create that did rent. A launcher that moves on to the
    # next offer after a 400 would then pay for a second machine.
    with pytest.raises(Exception, match="400"):
        sdk.create_instance(id=3, image="w:v1", disk=10, runtype="args")
    assert len(_asks(fake)) == 2
    assert len(fake.instances) == 1


async def test_search_asks_for_a_large_page(fake: FakeVast) -> None:
    """Placement filters states client-side, so the search must not stop at a
    short default page of the cheapest offers."""
    from vastai_operator.vast_client import SEARCH_LIMIT, OfferFilters

    client = VastClient(api_key="k", owner_uid="uid-1")
    await client.search_offers(OfferFilters(countries=("US",)))
    searches = [c for c in fake.calls if c["path"].startswith("/api/v0/bundles")]
    assert searches, "no search request was sent"
    body = searches[-1]["body"] or {}
    query = body.get("q", body) if isinstance(body, dict) else {}
    assert int(query.get("limit", 0)) == SEARCH_LIMIT


async def test_every_order_filter_is_known_to_the_sdk(fake: FakeVast) -> None:
    """The SDK refuses a query with a field outside its own list."""
    client = VastClient(api_key="k")
    await client.search_offers(OfferFilters(
        gpu_names=("RTX_4090", "RTX_5090"), min_gpu_ram_gb=24, min_cpu_cores=8, min_ram_gb=32,
        min_download_mbps=None, min_upload_mbps=10, min_cpu_ghz=2.5, min_reliability=0.9,
        countries=("US", "CA"), min_price_per_hour=0.01, max_price_per_hour=1,
        rental_type="interruptible", min_cuda_version=12.8,
    ))
    sent = next(c["body"] for c in fake.calls if "bundles" in c["path"] or "search" in c["path"])
    assert sent["cpu_ghz"] == {"gte": "2.5"}
    assert sent["cuda_max_good"] == {"gte": "12.8"}
    assert sent["cpu_ram"] == {"gte": 32000.0}
    assert "inet_down" not in sent
    assert sent["type"] == "bid"


async def test_order_skips_hosts_with_an_old_driver(
    fake: FakeVast, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from vastai_operator.handlers import order

    monkeypatch.setenv("VAST_API_KEY", "k")
    fake.offers.clear()
    fake.add_offer({"id": 71, "dph_total": 0.1, "cuda_max_good": 12.4})
    fake.add_offer({"id": 72, "dph_total": 0.2, "cuda_max_good": 12.8})
    patch = SimpleNamespace(status={})
    await order.on_create(
        spec={"gpu": {"names": ["RTX_4090"], "minCudaVersion": 12.8}}, name="o",
        namespace="default", patch=patch, logger=logging.getLogger("test"),
    )
    assert [o["id"] for o in patch.status["matchingOffers"]] == [72]
    assert patch.status["matchingOffers"][0]["cudaVersion"] == 12.8


async def test_create_without_an_image_leaves_it_to_the_template(fake: FakeVast) -> None:
    client = VastClient(api_key="k", owner_uid="uid-1")
    await client.create_instance(
        offer_id=1, image=None, disk_gb=8, env=None, onstart=None, ssh_key=None,
        template_hash_id="hash",
    )
    assert _asks(fake)[0]["body"]["template_hash_id"] == "hash"


async def test_a_recent_listing_is_shared(
    fake: FakeVast, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vast_client, "_inventory", {})
    first = await VastClient(api_key="k").list_instances()
    assert await VastClient(api_key="k").list_instances(max_age=60) is first
    assert await VastClient(api_key="other").list_instances(max_age=60) is not first
    assert await VastClient(api_key="k").list_instances() is not first

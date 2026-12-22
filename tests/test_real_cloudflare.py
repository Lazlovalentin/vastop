"""The tunnel controller against the real Cloudflare API, with a real connector.

    VASTOP_REAL_CLOUDFLARE=settings.json CLOUDFLARE_API_TOKEN_FILE=token \\
        uv run pytest tests/test_real_cloudflare.py -v -s

``settings.json`` is VAST_CLOUDFLARE. The token needs Cloudflare Tunnel Edit on
the account and DNS Edit on the zone. Every name has a new random UUID, and only
what this test made is deleted. Needs no Kubernetes cluster. With ``cloudflared``
installed it also sends requests through the public hostname.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.test_cloudflare import ClusterK8s, World
from vastai_operator.cloudflare.api import CloudflareApi
from vastai_operator.cloudflare.settings import CloudflareSettings
from vastai_operator.cloudflare.tunnels import CleanupPendingError, Tunnels
from vastai_operator.config import CONFIG

SETTINGS_FILE = os.environ.get("VASTOP_REAL_CLOUDFLARE", "")
pytestmark = pytest.mark.skipif(not SETTINGS_FILE, reason="VASTOP_REAL_CLOUDFLARE not set")

ANSWER = f"hello from {uuid.uuid4()}".encode()


class RealWorld(World):
    """World with the real API in place of the fake one."""

    def __init__(self, settings: CloudflareSettings, token: str) -> None:
        self.token = token
        self.settings = settings
        self.k8s = ClusterK8s()
        self.allowed = True
        self.api = CloudflareApi(token, CONFIG.cloudflare_api_url, self._guard)
        self.tunnels = Tunnels(self.k8s, self.api, replace(CONFIG, cloudflare=settings))

    def launch(self, name: str = "launch1", rental: int = 7) -> dict[str, Any]:
        obj = super().launch(name, rental)
        route = str(uuid.uuid4())
        spec = {"role": next(iter(self.settings.ports)),
                "route": {"id": route, "hostname": f"vastop-e2e-{route}.{self.settings.zone}"}}
        obj["spec"].update(spec)
        self.k8s.objects[("vastenrollments", name)]["spec"].update(spec)
        return obj

    def connector_token(self, tunnel_id: str) -> str:
        """The controller itself never reads this secret."""
        answer = httpx.get(
            f"{CONFIG.cloudflare_api_url}/accounts/{self.settings.account_id}"
            f"/cfd_tunnel/{tunnel_id}/token",
            headers={"Authorization": f"Bearer {self.token}"}, timeout=20)
        answer.raise_for_status()
        return str(answer.json()["result"])


def _remove(world: RealWorld, name: str) -> None:
    for _ in range(12):
        try:
            return world.delete(name)
        except CleanupPendingError as exc:
            print(f"cleanup of {name}: {exc}")
            time.sleep(10)
    raise AssertionError(f"{name} is not cleaned up")


@pytest.fixture
def world() -> Iterator[RealWorld]:
    settings = CloudflareSettings.from_json(Path(SETTINGS_FILE).read_text())
    assert settings is not None
    token = Path(os.environ["CLOUDFLARE_API_TOKEN_FILE"]).read_text().strip()
    world = RealWorld(settings, token)
    before = {t.id for t in world.api.list_tunnels(settings.account_id)}
    yield world
    for plural, name in list(world.k8s.objects):
        if plural == "vasttunnels":
            _remove(world, name)
    after = {t.id for t in world.api.list_tunnels(settings.account_id)}
    assert after == before, "the other tunnels are untouched and ours are gone"


def _wait(check: Callable[[], Any], what: str, timeout: float = 120) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = check()
        if found:
            return found
        time.sleep(3)
    raise AssertionError(f"timed out waiting for {what}")


def test_provision_heal_and_clean_up(world: RealWorld) -> None:
    zone = world.settings.zone_id
    host = world.launch("one", 7)["spec"]["route"]["hostname"]
    world.launch("two", 8)
    started = time.monotonic()
    one = world.tick("one")
    print(f"\nprovisioned in {time.monotonic() - started:.1f}s")
    two = world.tick("two")
    assert (one["phase"], two["phase"]) == ("Provisioned", "Provisioned")
    assert one["tunnelId"] != two["tunnelId"]

    tunnel_id = one["tunnelId"]
    (record,) = world.api.dns_records(zone, host)
    assert world.tick("one")["phase"] == "Provisioned"
    assert world.api.dns_records(zone, host) == [record]

    # A lost status is found again by name; a broken record is corrected.
    world.k8s.objects[("vasttunnels", "one")]["status"].clear()
    world.api.update_dns_record(zone, record.id, {
        "type": "CNAME", "name": host, "content": f"{uuid.uuid4()}.cfargotunnel.com",
        "proxied": False})
    assert world.tick("one")["tunnelId"] == tunnel_id
    assert world.api.dns_records(zone, host) == [record]

    _remove(world, "one")
    assert world.api.dns_records(zone, host) == []
    assert world.api.find_tunnels(world.settings.account_id, host.split(".")[0]) == []
    assert world.tick("two")["phase"] == "Provisioned"
    _remove(world, "one")


def test_tunnel_deleted_by_hand_is_not_made_again(world: RealWorld) -> None:
    world.launch()
    tunnel_id = world.tick()["tunnelId"]
    world.api.delete_tunnel(world.settings.account_id, tunnel_id)
    world.tick()
    assert world.reason() == "TunnelDeleted"


@pytest.mark.skipif(not shutil.which("cloudflared"), reason="cloudflared is not installed")
def test_connector_serves_the_public_name(world: RealWorld, tmp_path: Path) -> None:
    host = world.launch()["spec"]["route"]["hostname"]
    status = world.tick()
    server = ThreadingHTTPServer(
        ("127.0.0.1", world.settings.ports[next(iter(world.settings.ports))]), _Hello)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    own_config = tmp_path / "cloudflared.yml"  # not the one of the developer
    own_config.write_text("{}")
    connector = subprocess.Popen(
        ["cloudflared", "--config", str(own_config), "tunnel", "--no-autoupdate", "run"],
        env=os.environ | {"TUNNEL_TOKEN": world.connector_token(status["tunnelId"])},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait(lambda: world.tick()["phase"] == "Connected", "Connected")
        time.sleep(15)  # a lookup that comes too early is cached as "no such name"
        answer = _wait(lambda: _get(f"https://{host}/"), "an answer through the public name")
        # Works although the connector is attached. Its old connections may stay
        # open for minutes, but without the DNS record nothing leads to them.
        _remove(world, "launch1")
        assert world.api.dns_records(world.settings.zone_id, host) == []
        if answer.headers.get("cf-mitigated") == "challenge":
            pytest.xfail("the zone challenges clients that are not browsers (Bot Fight Mode)")
        assert answer.content == ANSWER
        _wait(lambda: _get(f"https://{host}/") is None, "the public name stops answering")
    finally:
        connector.terminate()
        connector.wait(timeout=30)
        server.shutdown()
        server.server_close()


class _Hello(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(len(ANSWER)))
        self.end_headers()
        self.wfile.write(ANSWER)

    def log_message(self, *_: Any) -> None:
        return


def _get(url: str) -> httpx.Response | None:
    """An answer of the worker or a challenge; None while the route is not up."""
    try:
        answer = httpx.get(url, timeout=10)
    except httpx.HTTPError as exc:
        print(f"no answer yet: {exc!r}")
        return None
    print(f"HTTP {answer.status_code}, cf-mitigated {answer.headers.get('cf-mitigated')}")
    known = answer.status_code == 200 or "cf-mitigated" in answer.headers
    return answer if known else None

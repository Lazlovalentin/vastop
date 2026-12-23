"""The few Cloudflare API calls a tunnel needs.

Answers can carry a tunnel secret, also the one to a create. Only the fields of
:class:`Tunnel` and :class:`DnsRecord` leave this module, and the connector token
that the broker asks for. An error names the HTTP status and Cloudflare's error
codes, never the text of the answer.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar
from uuid import UUID

import httpx

from ..problems import parse_time

# httpx logs every URL at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)

T = TypeVar("T")

TIMEOUT_SECONDS = 20.0
PAGE_SIZE = 100
MAX_PAGES = 200
# Over the limit Cloudflare blocks the token for up to five minutes.
RATE_LIMIT_SECONDS = 300.0


class CloudflareError(Exception):
    """The call failed or its result is unknown; look before doing it again."""

    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class NotFoundError(CloudflareError):
    pass


class RateLimitedError(CloudflareError):
    pass


class NoAnswerInTimeError(CloudflareError):
    pass


@dataclass(frozen=True)
class Tunnel:
    id: str
    name: str
    status: str
    deleted: bool
    created_at: dt.datetime | None

    @property
    def connected(self) -> bool:
        return self.status in ("healthy", "degraded")


@dataclass(frozen=True)
class DnsRecord:
    id: str
    name: str
    type: str
    content: str
    proxied: bool
    comment: str


@dataclass(frozen=True)
class ConnectorToken:
    """Lets cloudflared run the tunnel. The value is not part of the repr."""

    tunnel_id: str
    value: str = field(repr=False)


def _connector_token(raw: str) -> ConnectorToken:
    """The token is base64 of JSON; cloudflared reads the same fields from it."""
    return ConnectorToken(str(UUID(json.loads(base64.b64decode(raw, validate=True))["t"])), raw)


def _tunnel(raw: dict[str, Any]) -> Tunnel:
    return Tunnel(
        id=str(UUID(raw["id"])),
        name=str(raw["name"]),
        status=str(raw.get("status") or "inactive"),
        deleted=bool(raw.get("deleted_at")),
        created_at=parse_time(raw.get("created_at")),
    )


def _dns_record(raw: dict[str, Any]) -> DnsRecord:
    return DnsRecord(
        id=str(raw["id"]),
        name=str(raw["name"]).lower(),
        type=str(raw["type"]),
        content=str(raw.get("content") or "").lower(),
        proxied=bool(raw.get("proxied")),
        comment=str(raw.get("comment") or ""),
    )


class CloudflareApi:
    """Blocking. ``guard`` runs before every write and raises to forbid it."""

    def __init__(
        self,
        token: str,
        base_url: str,
        guard: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            follow_redirects=False,
        )
        self._guard = guard
        self._clock = clock
        self._lock = threading.Lock()
        self._blocked_until = float("-inf")

    def find_tunnels(self, account: str, name: str) -> list[Tunnel]:
        """Tunnels with exactly this name that are not deleted."""
        found = self._pages(
            "find tunnel", f"/accounts/{account}/cfd_tunnel",
            {"name": name, "is_deleted": "false"}, _tunnel,
        )
        return [t for t in found if t.name == name and not t.deleted]

    def list_tunnels(self, account: str) -> list[Tunnel]:
        found = self._pages(
            "list tunnels", f"/accounts/{account}/cfd_tunnel", {"is_deleted": "false"}, _tunnel
        )
        return [t for t in found if not t.deleted]

    def get_tunnel(self, account: str, tunnel_id: str) -> Tunnel | None:
        """None when it does not exist (any more)."""
        path = f"/accounts/{account}/cfd_tunnel/{tunnel_id}"
        try:
            tunnel = self._one("read tunnel", "GET", path, _tunnel)
        except NotFoundError:
            return None
        return None if tunnel.deleted else tunnel

    def connector_token(self, account: str, tunnel_id: str) -> ConnectorToken:
        """The current one: Cloudflare gives a new one after a rotation."""
        path = f"/accounts/{account}/cfd_tunnel/{tunnel_id}/token"
        token = self._one("read connector token", "GET", path, _connector_token)
        if token.tunnel_id != tunnel_id:
            raise CloudflareError("read connector token: it belongs to another tunnel")
        return token

    def create_tunnel(self, account: str, name: str) -> Tunnel:
        return self._one(
            "create tunnel", "POST", f"/accounts/{account}/cfd_tunnel", _tunnel,
            {"name": name, "config_src": "cloudflare"},
        )

    def delete_tunnel(self, account: str, tunnel_id: str) -> None:
        """Cloudflare refuses while connectors are attached, so drop them first."""
        path = f"/accounts/{account}/cfd_tunnel/{tunnel_id}"
        self._delete("disconnect tunnel", f"{path}/connections")
        self._delete("delete tunnel", path)

    def ingress(self, account: str, tunnel_id: str) -> list[dict[str, Any]]:
        path = f"/accounts/{account}/cfd_tunnel/{tunnel_id}/configurations"
        try:
            return self._one("read ingress", "GET", path, _ingress)
        except NotFoundError:
            return []

    def set_ingress(self, account: str, tunnel_id: str, ingress: list[dict[str, Any]]) -> None:
        path = f"/accounts/{account}/cfd_tunnel/{tunnel_id}/configurations"
        self._call("set ingress", "PUT", path, body={"config": {"ingress": ingress}})

    def dns_records(self, zone: str, name: str) -> list[DnsRecord]:
        """Every record of this name, of any type and any owner."""
        found = self._pages(
            "find DNS record", f"/zones/{zone}/dns_records", {"name.exact": name}, _dns_record
        )
        return [r for r in found if r.name == name]

    def create_dns_record(self, zone: str, body: dict[str, Any]) -> DnsRecord:
        return self._one(
            "create DNS record", "POST", f"/zones/{zone}/dns_records", _dns_record, body
        )

    def update_dns_record(self, zone: str, record_id: str, body: dict[str, Any]) -> DnsRecord:
        path = f"/zones/{zone}/dns_records/{record_id}"
        return self._one("update DNS record", "PATCH", path, _dns_record, body)

    def delete_dns_record(self, zone: str, record_id: str) -> None:
        self._delete("delete DNS record", f"/zones/{zone}/dns_records/{record_id}")

    def _one(
        self, what: str, method: str, path: str, parse: Callable[[Any], T],
        body: dict[str, Any] | None = None,
    ) -> T:
        return _parsed(what, parse, self._call(what, method, path, body=body)["result"])

    def _pages(
        self, what: str, path: str, query: dict[str, str], parse: Callable[[dict[str, Any]], T]
    ) -> list[T]:
        found: list[T] = []
        for page in range(1, MAX_PAGES + 1):
            params = {**query, "per_page": str(PAGE_SIZE), "page": str(page)}
            rows = self._call(what, "GET", path, params=params)["result"] or []
            found += [_parsed(what, parse, row) for row in rows]
            if len(rows) < PAGE_SIZE:
                return found
        raise CloudflareError(f"{what}: too many results")

    def _delete(self, what: str, path: str) -> None:
        try:
            self._call(what, "DELETE", path)
        except NotFoundError:
            return

    def _call(
        self, what: str, method: str, path: str, *,
        params: dict[str, str] | None = None, body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            wait = self._blocked_until - self._clock()
        if wait > 0:
            raise RateLimitedError(f"{what}: waiting for the rate limit", wait)
        if method != "GET":
            self._guard()
        try:
            answer = self._http.request(method, path, params=params, json=body)
        except httpx.TimeoutException as exc:
            raise NoAnswerInTimeError(f"{what}: {type(exc).__name__}") from None
        except httpx.HTTPError as exc:
            raise CloudflareError(f"{what}: {type(exc).__name__}") from None
        if answer.status_code == 429:
            seconds = _retry_after(answer)
            with self._lock:
                self._blocked_until = self._clock() + seconds
            raise RateLimitedError(f"{what}: rate limited", seconds)
        return _checked(what, answer)


def _parsed(what: str, parse: Callable[[Any], T], raw: Any) -> T:
    try:
        return parse(raw)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise CloudflareError(f"{what}: unexpected answer") from None


def _ingress(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Rules without empty fields, so that they can be compared."""
    rules = (raw.get("config") or {}).get("ingress") or []
    return [{key: value for key, value in rule.items() if value} for rule in rules]


def _retry_after(answer: httpx.Response) -> float:
    try:
        seconds = float(answer.headers["retry-after"])
    except (KeyError, ValueError):
        return RATE_LIMIT_SECONDS
    return min(max(seconds, 1.0), RATE_LIMIT_SECONDS)


def _checked(what: str, answer: httpx.Response) -> dict[str, Any]:
    try:
        body = answer.json()
    except ValueError:
        body = None
    if answer.is_success and isinstance(body, dict) and body.get("success") and "result" in body:
        return body
    message = f"{what}: HTTP {answer.status_code}{_codes(body)}"
    raise (NotFoundError if answer.status_code == 404 else CloudflareError)(message)


def _codes(body: Any) -> str:
    errors = body.get("errors") if isinstance(body, dict) else None
    codes = [str(e["code"]) for e in errors or [] if isinstance(e, dict) and type(e.get("code")) is int]
    return f", code {', '.join(codes)}" if codes else ""

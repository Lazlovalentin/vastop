"""Which roles get a public route, and where. Shared by both processes."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_ID = re.compile(r"[0-9a-f]{32}")
_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_ZONE = re.compile(rf"{_LABEL}(\.{_LABEL})+")
# A route adds a label of up to 63 characters and a dot; DNS allows 253.
MAX_ZONE = 189


@dataclass(frozen=True)
class CloudflareSettings:
    """``ports`` maps a role to the port its agent listens on, on loopback."""

    account_id: str
    zone_id: str
    zone: str
    ports: Mapping[str, int]

    @classmethod
    def from_json(cls, text: str) -> CloudflareSettings | None:
        """None when the component is off. Raises ValueError on anything unclear."""
        if not text:
            return None
        raw = json.loads(text)
        if not isinstance(raw, dict) or set(raw) != {"accountId", "zoneId", "zone", "roles"}:
            raise ValueError("cloudflare: accountId, zoneId, zone and roles are required")
        for name in ("accountId", "zoneId"):
            if not isinstance(raw[name], str) or not _ID.fullmatch(raw[name]):
                raise ValueError(f"cloudflare: {name} must be 32 hexadecimal characters")
        zone = raw["zone"]
        if not isinstance(zone, str) or len(zone) > MAX_ZONE or not _ZONE.fullmatch(zone):
            raise ValueError("cloudflare: zone must be a lowercase domain name")
        return cls(raw["accountId"], raw["zoneId"], zone, _ports(raw["roles"]))


def _ports(roles: Any) -> dict[str, int]:
    if not isinstance(roles, dict) or not roles:
        raise ValueError("cloudflare: roles must name at least one role")
    ports = {}
    for role, value in roles.items():
        port = value.get("port") if isinstance(value, dict) and set(value) == {"port"} else None
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"cloudflare: roles.{role} needs a port and nothing else")
        ports[role] = port
    return ports

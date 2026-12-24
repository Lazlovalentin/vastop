"""The public name of a rental, made before it is launched."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping

from ..config import CONFIG

ROUTE_ID_ENV = "VASTOP_ROUTE_ID"
HOSTNAME_ENV = "VASTOP_ROUTE_HOSTNAME"
CONNECTOR_URL_ENV = "VASTOP_CONNECTOR_URL"
MAX_WORKER_NAME = 26  # with "-" and a UUID that makes 63, the longest DNS label


def new_route(role: str, worker_name: str) -> dict[str, str] | None:
    """A fresh route for one rental; None for a role without a public route."""
    settings = CONFIG.cloudflare
    if settings is None or role not in settings.ports:
        return None
    route_id = str(uuid.uuid4())
    label = re.sub(r"[^a-z0-9]+", "-", worker_name.lower())[:MAX_WORKER_NAME].strip("-")
    return {"id": route_id, "hostname": f"{label or 'worker'}-{route_id}.{settings.zone}"}


def launch_env(route: Mapping[str, str] | None) -> dict[str, str]:
    if not route:
        return {}
    env = {ROUTE_ID_ENV: route["id"], HOSTNAME_ENV: route["hostname"]}
    return env | ({CONNECTOR_URL_ENV: CONFIG.connector_url} if CONFIG.connector_url else {})

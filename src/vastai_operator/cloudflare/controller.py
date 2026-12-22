"""kopf handlers of the tunnel process. Imports nothing from ``handlers``: those
would register here as well and run a second operator."""

from __future__ import annotations

import logging
import os
from typing import Any

import kopf
from kubernetes import client as k8s_client

from .. import leadership
from ..config import CONFIG
from ..metrics import load_config
from .api import CloudflareApi
from .metrics import watch_orphans
from .routes import PLURAL
from .tunnels import FINALIZER, CleanupPendingError, Tunnels

GROUP, VERSION = CONFIG.api_group, CONFIG.api_version
TICK_SECONDS = 15.0

_tunnels: Tunnels | None = None


def tunnels() -> Tunnels:
    assert _tunnels is not None, "set at startup"
    return _tunnels


@kopf.on.startup()
async def configure(settings: kopf.OperatorSettings, **_: Any) -> None:
    global _tunnels
    settings.persistence.finalizer = FINALIZER
    settings.posting.level = logging.WARNING
    settings.watching.server_timeout = 270
    settings.execution.max_workers = 10
    load_config(None)
    _tunnels = Tunnels(
        k8s_client.CustomObjectsApi(),
        CloudflareApi(
            os.environ[CONFIG.cloudflare_token_env], CONFIG.cloudflare_api_url, leadership.guard
        ),
    )
    await leadership.start()
    watch_orphans(_tunnels.orphans)


@kopf.on.cleanup()
async def hand_over(**_: Any) -> None:
    await leadership.stop()


# Without the delay the first tick comes before kopf has stored the finalizer.
@kopf.timer(GROUP, VERSION, PLURAL, interval=TICK_SECONDS, initial_delay=1.0)
def reconcile(namespace: str | None, name: str, uid: str, **_: Any) -> None:
    tunnels().reconcile(str(namespace), name, uid)


@kopf.on.delete(GROUP, VERSION, PLURAL)
def remove(namespace: str | None, name: str, uid: str, **_: Any) -> None:
    try:
        tunnels().cleanup(str(namespace), name, uid)
    except CleanupPendingError as exc:
        raise kopf.TemporaryError(f"Cloudflare not cleaned up yet: {exc}", delay=exc.delay) from exc

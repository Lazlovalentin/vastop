"""Metrics of the tunnel process, read from the Kubernetes API at each scrape."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from ..timeutils import seconds_since
from .tunnels import condition

logger = logging.getLogger(__name__)

ORPHAN_CHECK_SECONDS = 600.0
_orphans: int | None = None


def watch_orphans(find: Callable[[], list[str]]) -> None:
    """Look for tunnels without an owner now and then every ten minutes."""

    def _loop() -> None:
        pause = threading.Event()
        while True:
            check_orphans(find)
            pause.wait(ORPHAN_CHECK_SECONDS)

    threading.Thread(target=_loop, name="tunnel-orphans", daemon=True).start()


def check_orphans(find: Callable[[], list[str]]) -> None:
    global _orphans
    try:
        names = find()
    except Exception as exc:
        # An old number would be worse than none.
        _orphans = None
        logger.warning("Cannot look for orphaned tunnels: %s", exc)
        return
    _orphans = len(names)
    if names:
        logger.warning("Tunnels without a VastTunnel: %s", ", ".join(names))


class TunnelCollector(Collector):
    def __init__(
        self, list_tunnels: Callable[[], Iterable[dict[str, Any]]], is_leader: Callable[[], bool]
    ) -> None:
        self._list_tunnels = list_tunnels
        self._is_leader = is_leader

    def describe(self) -> Iterable[Metric]:
        return []  # keeps registration from calling the Kubernetes API

    def collect(self) -> Iterator[Metric]:
        leader = self._is_leader()
        yield GaugeMetricFamily(
            "vastop_tunnel_leader", "1 on the active tunnel controller, 0 on a standby.",
            value=leader,
        )
        if not leader:
            return
        labels = ["namespace", "vasttunnel", "vastinstance"]
        waiting = GaugeMetricFamily(
            "vastop_tunnel_unprovisioned_seconds",
            "How long the route of a rental has been missing or wrong.",
            labels=[*labels, "reason"],
        )
        deleting = GaugeMetricFamily(
            "vastop_tunnel_cleanup_seconds",
            "How long the deletion of a tunnel and its DNS record has been running.",
            labels=labels,
        )
        for obj in self._list_tunnels():
            meta = obj["metadata"]
            key = [meta["namespace"], meta["name"], obj["spec"]["instance"]["name"]]
            if meta.get("deletionTimestamp"):
                deleting.add_metric(key, seconds_since(meta["deletionTimestamp"]) or 0)
                continue
            state = condition(obj.get("status") or {}, "Provisioned")
            if state.get("status") != "True":
                since = state.get("lastTransitionTime") or meta["creationTimestamp"]
                reason = state.get("reason") or "Pending"
                waiting.add_metric([*key, reason], seconds_since(since) or 0)
        yield waiting
        yield deleting
        if _orphans is not None:
            yield GaugeMetricFamily(
                "vastop_tunnel_orphans",
                "Tunnels at Cloudflare that look like ours but have no VastTunnel.",
                value=_orphans,
            )

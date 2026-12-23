"""What rentals cost per hour, from the raw rows Vast.ai lists."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def rental_cost(row: dict[str, Any]) -> float:
    """Dollars per hour of one rental: GPU and storage, without traffic.

    ``dph_total`` includes the storage. A stopped rental pays only for that.
    """
    storage = row.get("storage_total_cost")
    if storage is not None and "stopped" in (row.get("cur_state"), row.get("intended_status")):
        return float(storage)
    return float(row.get("dph_total") or 0.0)


def hourly_cost(instances: Iterable[dict[str, Any]]) -> float:
    return sum(map(rental_cost, instances), 0.0)

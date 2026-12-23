"""Credit and spend of the Vast.ai account, polled for the metrics.

Covers the account of the operator's own API key only, with every rental on it,
also those the operator does not manage. Keys from ``apiKeySecretRef`` are not
polled. A scrape never calls Vast.ai: it gets the last reading.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass

from .config import CONFIG
from .spend import hourly_cost
from .vast_client import Account, VastClient

logger = logging.getLogger(__name__)

# An older reading is not reported any more. VastCreditUnreadable fires by then.
MAX_AGE_SECONDS = 3600


@dataclass(frozen=True)
class Reading:
    account: Account
    spend_per_hour: float
    read_at: float  # unix time


@dataclass
class _State:
    task: asyncio.Task[None] | None = None
    reading: Reading | None = None


_state = _State()


def polling() -> bool:
    return _state.task is not None


def last_success() -> float:
    """Unix time of the last reading, 0 before the first one."""
    return _state.reading.read_at if _state.reading else 0.0


def current() -> Reading | None:
    reading = _state.reading
    if reading is None or time.time() - reading.read_at > MAX_AGE_SECONDS:
        return None
    return reading


async def poll(client: VastClient) -> None:
    """Take one reading. Never raises: a failure shows in ``last_success``.

    The text of an error and its traceback are not logged: they can hold the
    answer (personal data) or the URL with the API key.
    """
    operation = "show_user"
    try:
        account = await client.show_account()
        operation = "show_instances"
        rentals = await client.list_instances(max_age=CONFIG.sync_interval_seconds)
        _state.reading = Reading(account, hourly_cost(rentals), time.time())
    except Exception as exc:
        cause = exc.__cause__ or exc.__context__ or exc
        logger.warning(
            "Cannot read the Vast.ai account: %s failed with %s, HTTP status %s",
            operation, type(cause).__name__, getattr(exc, "status_code", None),
        )


async def _poll_forever(client: VastClient) -> None:
    while True:
        await poll(client)
        await asyncio.sleep(CONFIG.account_poll_seconds)


def start() -> None:
    """Poll in the running event loop. Call it on the active operator only."""
    key = os.getenv(CONFIG.default_api_key_env)
    if not key:
        logger.info("No account metrics: the operator has no API key of its own")
        return
    _state.task = asyncio.create_task(_poll_forever(VastClient(key)), name="account-poll")


def stop() -> None:
    if _state.task is not None:
        _state.task.cancel()
    _state.task = _state.reading = None

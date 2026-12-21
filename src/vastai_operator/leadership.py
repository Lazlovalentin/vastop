"""One active operator: a Kubernetes Lease and a check before every paid call.

:func:`start` runs inside kopf's startup activity and returns only once this
process holds the Lease. kopf starts watching after startup, so a standby
runs no handler and no timer. A renewal thread keeps the Lease; when it cannot
be renewed in time the process exits, like controller-runtime does, and the
restarted container becomes a standby.

A Lease does not make external calls exactly-once: a paused process can wake
up after another one took over. :func:`guard` therefore re-reads the Lease
right before each Vast.ai write, and ``operations.py`` covers the call that
was already on the wire.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from kubernetes import client as k8s_client

from .config import CONFIG, OperatorConfig

logger = logging.getLogger(__name__)

API_TIMEOUT_SECONDS = 5


class NotLeaderError(RuntimeError):
    """This process may not change anything on Vast.ai (any more)."""


class NotSentError(NotLeaderError):
    """The check failed before the call, so Vast.ai never saw it."""


class Elector:
    """Holds one Lease. Expiry is measured on the local clock from the moment
    a renewal was *observed*, so clocks of different nodes are never compared."""

    def __init__(
        self,
        api: Any,
        *,
        namespace: str,
        name: str,
        identity: str,
        duration: float,
        renew_deadline: float,
        retry_period: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not retry_period < renew_deadline < duration:
            raise ValueError("lease timings must satisfy retry < renew deadline < duration")
        self._api = api
        self.namespace = namespace
        self.name = name
        self.identity = identity
        self.duration = duration
        self.renew_deadline = renew_deadline
        self.retry_period = retry_period
        self._clock = clock
        self._observed: tuple[Any, float] | None = None
        self._term: int | None = None  # leaseTransitions of our own holding
        self._renewed_at = float("-inf")
        self._stop = threading.Event()

    def _read(self) -> Any:
        return self._api.read_namespaced_lease(
            self.name, self.namespace, _request_timeout=API_TIMEOUT_SECONDS
        )

    def _read_twice(self) -> Any:
        """One dropped request must not cost a launch."""
        try:
            return self._read()
        except Exception:
            return self._read()

    def try_acquire(self) -> bool:
        """Take or renew the Lease. False = somebody else holds it."""
        started = self._clock()
        now = dt.datetime.now(dt.UTC)
        try:
            lease = self._read()
        except k8s_client.ApiException as exc:
            if exc.status != 404:
                raise
            return self._create(started, now)

        spec = lease.spec
        mine = spec.holder_identity == self.identity and spec.lease_transitions == self._term
        if not mine:
            if self._term is not None or not self._expired(lease):
                return False  # a lost lease is never taken back by this process
            spec.holder_identity = self.identity
            spec.acquire_time = now
            spec.lease_transitions = int(spec.lease_transitions or 0) + 1
        spec.lease_duration_seconds = int(self.duration)
        spec.renew_time = now
        # resourceVersion from the read makes this a compare-and-swap.
        return self._write(
            lambda: self._api.replace_namespaced_lease(
                self.name, self.namespace, lease, _request_timeout=API_TIMEOUT_SECONDS
            ),
            started,
            int(spec.lease_transitions or 0),
        )

    def _create(self, started: float, now: dt.datetime) -> bool:
        if self._term is not None:
            return False  # our Lease was deleted; someone else may be taking over
        body = k8s_client.V1Lease(
            metadata=k8s_client.V1ObjectMeta(name=self.name, namespace=self.namespace),
            spec=k8s_client.V1LeaseSpec(
                holder_identity=self.identity,
                lease_duration_seconds=int(self.duration),
                acquire_time=now,
                renew_time=now,
                lease_transitions=0,
            ),
        )
        return self._write(
            lambda: self._api.create_namespaced_lease(
                self.namespace, body, _request_timeout=API_TIMEOUT_SECONDS
            ),
            started,
            0,
        )

    def _write(self, call: Callable[[], Any], started: float, term: int) -> bool:
        try:
            call()
        except k8s_client.ApiException as exc:
            if exc.status == 409:
                return False
            raise
        self._term = term
        self._renewed_at = started
        return True

    def _expired(self, lease: Any) -> bool:
        if not lease.spec.holder_identity:
            return True  # released
        record = (lease.spec.holder_identity, lease.spec.renew_time)
        if self._observed is None or self._observed[0] != record:
            self._observed = (record, self._clock())
            return False
        held_for = float(lease.spec.lease_duration_seconds or self.duration)
        return self._clock() - self._observed[1] >= held_for

    @property
    def fresh(self) -> bool:
        return self._term is not None and self._clock() - self._renewed_at < self.renew_deadline

    def guard(self) -> None:
        """Raise unless this process holds the Lease right now."""
        if not self.fresh:
            raise NotLeaderError("lease was not renewed in time")
        try:
            spec = self._read_twice().spec
        except Exception as exc:
            raise NotLeaderError(f"cannot confirm the lease: {exc}") from exc
        if spec.holder_identity != self.identity or spec.lease_transitions != self._term:
            raise NotLeaderError(f"lease is held by {spec.holder_identity}")

    def renew_until_lost(self) -> None:
        """Renew in a loop; returns when the Lease is lost or released."""
        while not self._stop.wait(self.retry_period):
            try:
                if not self.try_acquire() and not self._still_ours():
                    return
            except Exception as exc:
                logger.warning("Lease renewal failed: %s", exc)
            if not self.fresh:
                return

    def _still_ours(self) -> bool:
        """After a refused renewal: was it a write conflict or a new holder?"""
        spec = self._read().spec
        return bool(
            spec.holder_identity == self.identity and spec.lease_transitions == self._term
        )

    def release(self) -> None:
        """Hand over at once instead of letting the standby wait for expiry."""
        self._stop.set()
        if self._term is None:
            return
        try:
            lease = self._read()
            if lease.spec.holder_identity == self.identity:
                lease.spec.holder_identity = ""
                self._api.replace_namespaced_lease(
                    self.name, self.namespace, lease, _request_timeout=API_TIMEOUT_SECONDS
                )
        except Exception as exc:
            logger.warning("Lease not released (%s); it will expire", exc)
        self._renewed_at = float("-inf")

    @property
    def released(self) -> bool:
        return self._stop.is_set()


_elector: Elector | None = None
_started = False


def is_active() -> bool:
    """Whether this process is the working operator, not a waiting standby."""
    return _started and (_elector is None or (_elector.fresh and not _elector.released))


def guard() -> None:
    """Called right before every Vast.ai write. No-op without leader election."""
    if _elector is not None:
        _elector.guard()


def _renew_or_exit(elector: Elector) -> None:
    elector.renew_until_lost()
    if not elector.released:
        # No cleanup on purpose: handlers must not run another line. A create
        # that is on the wire is settled by the next leader.
        logger.critical("Lost the leader lease; exiting")
        logging.shutdown()
        os._exit(1)


async def start(config: OperatorConfig = CONFIG) -> None:
    """Block until this process is the active operator."""
    global _elector, _started
    if not config.lease_namespace:
        logger.warning(
            "Leader election is off (no VAST_LEASE_NAMESPACE, not in a cluster): "
            "make sure no other operator works on these resources"
        )
        _started = True
        return
    elector = Elector(
        k8s_client.CoordinationV1Api(),
        namespace=config.lease_namespace,
        name=config.lease_name,
        identity=f"{socket.gethostname()}_{uuid.uuid4().hex[:8]}",
        duration=config.lease_duration_seconds,
        renew_deadline=config.lease_renew_deadline_seconds,
        retry_period=config.lease_retry_seconds,
    )
    logger.info("Waiting for lease %s/%s", elector.namespace, elector.name)
    while not await _try(elector):
        await asyncio.sleep(elector.retry_period)
    _elector = elector
    _started = True
    threading.Thread(
        target=_renew_or_exit, args=(elector,), name="lease-renewal", daemon=True
    ).start()
    logger.info("Active operator: %s", elector.identity)


async def _try(elector: Elector) -> bool:
    try:
        return await asyncio.to_thread(elector.try_acquire)
    except Exception as exc:
        logger.warning("Cannot reach lease %s/%s: %s", elector.namespace, elector.name, exc)
        return False


async def stop() -> None:
    if _elector is not None:
        await asyncio.to_thread(_elector.release)

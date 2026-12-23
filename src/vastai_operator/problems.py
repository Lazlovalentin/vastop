"""Which alertable problem a VastInstance has right now, read from its status.

Level-based on purpose: the answer depends only on the current object, so a
problem stays reported until it is gone, across operator restarts.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from .launcher import was_launched

INSTANCE_TERMINATED = "InstanceTerminated"
RENTAL_EXPIRED = "RentalExpired"
INSTANCE_FAILED = "InstanceFailed"
INSTANCE_STOPPED = "InstanceStopped"
WORKER_UNHEALTHY = "WorkerUnhealthy"
LAUNCH_TIMED_OUT = "LaunchTimedOut"
OPERATION_BLOCKED = "OperationBlocked"
SPEND_LIMIT_REACHED = "SpendLimitReached"

PROBLEMS = (
    INSTANCE_TERMINATED,
    RENTAL_EXPIRED,
    INSTANCE_FAILED,
    INSTANCE_STOPPED,
    WORKER_UNHEALTHY,
    LAUNCH_TIMED_OUT,
    OPERATION_BLOCKED,
    SPEND_LIMIT_REACHED,
)

# Part of the message when a rental runs another template than the one asked for.
WRONG_TEMPLATE = "the rental runs template"

# Vast.ai may drop a rental shortly before its end date.
EXPIRY_TOLERANCE = dt.timedelta(minutes=5)


def parse_time(value: Any) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def lost_rental(status: dict[str, Any]) -> str:
    """Why a rental that Vast.ai no longer lists is gone: its term or its host.

    Compares with the moment the loss was seen, so the answer does not change
    when the end date passes later.
    """
    end = parse_time(status.get("rentalEndTime"))
    if end is None:
        return INSTANCE_TERMINATED
    seen = parse_time(status.get("phaseTransitionTime")) or dt.datetime.now(dt.UTC)
    return RENTAL_EXPIRED if seen >= end - EXPIRY_TOLERANCE else INSTANCE_TERMINATED


def machine_at_fault(status: dict[str, Any]) -> bool:
    """Whether a rental that must be replaced failed because of its machine.

    Not when it was outbid, its term ended or it got the wrong template. Nor
    when it is gone from Vast.ai: nobody can tell who removed it.
    """
    message = str(status.get("message") or "")
    if WRONG_TEMPLATE in message or "not found on vast.ai" in message.lower():
        return False
    if status.get("interruptible") and status.get("phase") == "Stopped":
        return False
    end = parse_time(status.get("rentalEndTime"))
    return end is None or dt.datetime.now(dt.UTC) < end - EXPIRY_TOLERANCE


def rental_gone(status: dict[str, Any]) -> bool:
    """Vast.ai no longer lists the rental, although its id is still in status."""
    message = str(status.get("message") or "").lower()
    return status.get("phase") == "Failed" and "not found on vast.ai" in message


def current_problems(status: dict[str, Any]) -> set[str]:
    """The rental has at most one problem; what keeps launches back comes on top."""
    problems = {OPERATION_BLOCKED} if status.get("operationBlocked") else set()
    if status.get("spendLimit"):
        problems.add(SPEND_LIMIT_REACHED)
    rental = _rental_problem(status)
    if rental:
        problems.add(rental)
    return problems


def _rental_problem(status: dict[str, Any]) -> str | None:
    phase = status.get("phase")
    if phase == "Failed":
        return lost_rental(status) if rental_gone(status) else INSTANCE_FAILED
    if phase == "Stopped":
        return INSTANCE_STOPPED
    if not status.get("instanceId"):
        # The old rental is gone and its replacement could not be launched yet.
        # An observed rental (ObserveOnly) never has an instanceId.
        if was_launched(status) and not status.get("observedInstanceId"):
            return INSTANCE_TERMINATED
    elif status.get("workerHealthy") is False:
        return WORKER_UNHEALTHY
    late = phase == "Creating" and status.get("launchTimedOut")
    return LAUNCH_TIMED_OUT if late else None

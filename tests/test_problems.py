from __future__ import annotations

import pytest

from vastai_operator.problems import current_problems, parse_time

GONE = {"phase": "Failed", "message": "Instance 7 not found on Vast.ai", "instanceId": 7}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({}, set()),
        ({"phase": "Running", "instanceId": 7}, set()),
        ({"phase": "Running", "instanceId": 7, "workerHealthy": True}, set()),
        ({"phase": "Running", "instanceId": 7, "workerHealthy": None}, set()),
        ({"phase": "Running", "instanceId": 7, "workerHealthy": False}, {"WorkerUnhealthy"}),
        ({"phase": "Stopped", "instanceId": 7, "workerHealthy": False}, {"InstanceStopped"}),
        ({"phase": "Failed", "instanceId": 7, "message": "Vast status: error"}, {"InstanceFailed"}),
        ({"phase": "Failed", "instanceId": 7}, {"InstanceFailed"}),
        (GONE, {"InstanceTerminated"}),
        # First launch still being retried: nothing was lost.
        ({"phase": "Resolving"}, set()),
        # Relaunch pending: there is no rental although there was one.
        ({"phase": "Resolving", "lastLaunchTime": "2026-01-01T00:00:00+00:00"}, {"InstanceTerminated"}),
        ({"phase": "Running", "resolvedTemplate": "t@1", "observedInstanceId": 9}, set()),
        (
            {"phase": "Running", "instanceId": 7, "operationBlocked": "surplus rentals [8]"},
            {"OperationBlocked"},
        ),
        ({"phase": "Creating", "instanceId": 7, "launchTimedOut": True}, {"LaunchTimedOut"}),
        ({"phase": "Creating", "observedInstanceId": 9, "launchTimedOut": True}, {"LaunchTimedOut"}),
        ({"phase": "Creating", "instanceId": 7}, set()),
        ({"phase": "Failed", "instanceId": 7, "launchTimedOut": True}, {"InstanceFailed"}),
        ({**GONE, "operationBlocked": "x"}, {"OperationBlocked", "InstanceTerminated"}),
    ],
)
def test_current_problems(status, expected):
    assert current_problems(status) == expected


@pytest.mark.parametrize(
    ("end", "seen", "expected"),
    [
        ("2026-01-02T00:00:00+00:00", "2026-01-02T00:00:40+00:00", "RentalExpired"),
        ("2026-01-02T00:00:00+00:00", "2026-01-01T23:57:00+00:00", "RentalExpired"),
        ("2026-01-02T00:00:00+00:00", "2026-01-01T12:00:00+00:00", "InstanceTerminated"),
        ("2020-01-01T00:00:00+00:00", None, "RentalExpired"),
        ("2099-01-01T00:00:00+00:00", None, "InstanceTerminated"),
        (None, "2026-01-01T12:00:00+00:00", "InstanceTerminated"),
        ("garbage", "2026-01-01T12:00:00+00:00", "InstanceTerminated"),
    ],
)
def test_lost_rental_is_expired_only_around_its_end_date(end, seen, expected):
    assert current_problems({**GONE, "rentalEndTime": end, "phaseTransitionTime": seen}) == {expected}


def test_parse_time_treats_naive_as_utc():
    assert parse_time("2026-01-01T00:00:00") == parse_time("2026-01-01T00:00:00Z")

"""Container start failures reported by Vast.ai must not look like booting."""

from __future__ import annotations

from typing import Any

import pytest

from vastai_operator.vast_client import InstanceState, args_for_onstart

LIVE_MSG = (
    "Error response from daemon: failed to create task for container: failed to create "
    "shim task: OCI runtime create failed: runc create failed: unable to start container "
    'process: error during container init: exec: "python3 /healthserver.py": stat python3 '
    "/healthserver.py: no such file or directory: unknown\nError: failed to start containers: C.1"
)


def _raw(**kw: Any) -> dict[str, Any]:
    base = {"id": 1, "actual_status": "created", "intended_status": "stopped", "dph_total": 0.04}
    base.update(kw)
    return base


def test_live_start_error_is_detected() -> None:
    state = InstanceState.from_api(_raw(status_msg=LIVE_MSG))
    assert state.container_error is not None
    assert state.container_error.startswith("Error response from daemon")
    assert "\n" not in state.container_error
    assert len(state.container_error) <= 300


@pytest.mark.parametrize(
    "msg",
    [
        "pull access denied for reg/x, repository does not exist",
        "manifest unknown: manifest unknown",
        "Error: failed to start containers: C.5",
    ],
)
def test_other_start_errors(msg: str) -> None:
    assert InstanceState.from_api(_raw(status_msg=msg)).container_error


@pytest.mark.parametrize("msg", [None, "", "pulling image", "success, running w:v1", "loading"])
def test_normal_messages_are_not_errors(msg: str | None) -> None:
    assert InstanceState.from_api(_raw(status_msg=msg)).container_error is None


def test_running_instance_ignores_stale_error() -> None:
    state = InstanceState.from_api(_raw(actual_status="running", status_msg=LIVE_MSG))
    assert state.container_error is None


def test_args_for_onstart_uses_shell() -> None:
    assert args_for_onstart("python3 /x.py --a 1") == ["sh", "-c", "python3 /x.py --a 1"]

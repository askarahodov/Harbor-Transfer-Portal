"""Regression tests for bounded process teardown; no real taskkill is run."""

from __future__ import annotations

import asyncio
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.regctl_service import (
    AsyncioCommandRunner,
    RegctlServiceError,
    regctl_retry_verdict,
)
from app.utils import process_tree


@pytest.mark.parametrize("returncode, expected", [(0, True), (1, False), (128, False)])
def test_windows_taskkill_checks_exit_code(
    monkeypatch: pytest.MonkeyPatch, returncode: int, expected: bool
) -> None:
    run = Mock(return_value=subprocess.CompletedProcess(["taskkill"], returncode))
    monkeypatch.setattr(process_tree.subprocess, "run", run)
    assert process_tree._windows_taskkill_tree(1234) is expected
    assert run.call_args.args[0] == ["taskkill", "/PID", "1234", "/T", "/F"]
    assert run.call_args.kwargs["timeout"] == 10


def test_windows_taskkill_timeout_is_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(side_effect=subprocess.TimeoutExpired("taskkill", 10))
    monkeypatch.setattr(process_tree.subprocess, "run", run)
    assert not process_tree._windows_taskkill_tree(1234)


def test_reaped_windows_parent_is_not_targeted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_tree.sys, "platform", "win32")
    kill = Mock(return_value=True)
    monkeypatch.setattr(process_tree, "_windows_taskkill_tree", kill)
    assert not process_tree.terminate_process_tree(Mock(pid=1234, returncode=0))
    kill.assert_not_called()


@pytest.mark.parametrize("pid", [0, -1, True])
def test_invalid_pid_is_not_targeted(monkeypatch: pytest.MonkeyPatch, pid: int) -> None:
    kill = Mock(return_value=True)
    monkeypatch.setattr(process_tree, "_posix_kill_group", kill)
    monkeypatch.setattr(process_tree, "_windows_taskkill_tree", kill)
    assert not process_tree.terminate_process_tree(Mock(pid=pid))
    kill.assert_not_called()


def test_failed_signal_does_not_wait_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_tree, "terminate_process_tree", Mock(return_value=False))
    child = Mock(wait=AsyncMock())
    with pytest.raises(process_tree.ProcessTreeStopError, match="request failed"):
        asyncio.run(process_tree.stop_process_tree(child))
    child.wait.assert_not_awaited()


def test_reap_has_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_tree, "terminate_process_tree", Mock(return_value=True))

    async def stuck() -> None:
        await asyncio.Event().wait()

    child = Mock(wait=AsyncMock(side_effect=stuck))

    async def scenario() -> None:
        with pytest.raises(process_tree.ProcessTreeStopError, match="could not be confirmed"):
            await asyncio.wait_for(
                process_tree.stop_process_tree(child, reap_timeout=0.01), timeout=1
            )

    asyncio.run(scenario())


def test_graceful_failure_escalates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_tree.sys, "platform", "linux")
    kill = Mock(side_effect=[False, True])
    monkeypatch.setattr(process_tree, "terminate_process_tree", kill)
    child = Mock(wait=AsyncMock(return_value=0))
    asyncio.run(process_tree.stop_process_tree(child, sig=2, escalate_after=0.01, hard_sig=9))
    assert [call.args[1] for call in kill.call_args_list] == [2, 9]
    child.wait.assert_awaited_once()


def test_regctl_stop_failure_is_not_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = AsyncMock(side_effect=process_tree.ProcessTreeStopError("request failed"))
    monkeypatch.setattr("app.services.regctl_service.stop_process_tree", stop)
    with pytest.raises(RegctlServiceError) as exc:
        asyncio.run(AsyncioCommandRunner()._stop(Mock()))
    assert exc.value.code == "regctl_process_stop_failed"
    assert regctl_retry_verdict(exc.value) is None

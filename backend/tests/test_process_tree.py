"""Regression tests for bounded process teardown; no real taskkill is run."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.helm_oci_service import AsyncioHelmCommandRunner, HelmServiceError
from app.services.nexus_service import AsyncioCommandRunner as NexusRunner
from app.services.nexus_service import NexusServiceError
from app.services.regctl_service import (
    AsyncioCommandRunner,
    RegctlServiceError,
    regctl_retry_verdict,
)
from app.services.skopeo_service import AsyncioCommandRunner as SkopeoRunner
from app.services.skopeo_service import SkopeoServiceError, skopeo_retry_verdict
from app.utils import process_tree


@pytest.mark.parametrize("returncode, expected", [(0, True), (1, False), (128, False)])
def test_windows_taskkill_checks_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, returncode: int, expected: bool
) -> None:
    executable = tmp_path / "taskkill.exe"
    monkeypatch.setattr(process_tree, "_windows_taskkill_path", lambda: executable)
    run = Mock(return_value=subprocess.CompletedProcess([str(executable)], returncode))
    monkeypatch.setattr(process_tree.subprocess, "run", run)
    assert process_tree._windows_taskkill_tree(1234) is expected
    assert run.call_args.args[0] == [str(executable), "/PID", "1234", "/T", "/F"]
    assert run.call_args.kwargs["timeout"] == 10


def test_windows_taskkill_timeout_is_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(process_tree, "_windows_taskkill_path", lambda: tmp_path / "taskkill.exe")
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


def test_pipe_eof_has_deadline() -> None:
    async def scenario() -> None:
        async def stuck() -> str:
            await asyncio.Event().wait()
            return ""

        stdout = asyncio.create_task(stuck())
        stderr = asyncio.create_task(stuck())
        with pytest.raises(process_tree.ProcessTreeStopError, match="drain did not complete"):
            await asyncio.wait_for(
                process_tree.collect_process_output(stdout, stderr, timeout=0.01), timeout=1
            )
        await asyncio.gather(stdout, stderr, return_exceptions=True)
        assert stdout.cancelled() and stderr.cancelled()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["helm", "skopeo", "nexus"])
def test_runner_stop_failure_is_explicit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    async def scenario() -> None:
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()
        stdout.feed_eof()
        stderr.feed_eof()

        async def stuck() -> int:
            await asyncio.Event().wait()
            return 0

        child = Mock(stdout=stdout, stderr=stderr, stdin=None, wait=stuck)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
        monkeypatch.setattr(
            process_tree,
            "stop_process_tree",
            AsyncMock(side_effect=process_tree.ProcessTreeStopError("request failed")),
        )
        if kind == "helm":
            with pytest.raises(HelmServiceError) as helm_exc:
                await AsyncioHelmCommandRunner().run(
                    ("helm", "version"), timeout_seconds=0.01, output_limit_bytes=32,
                    env={}, cwd=tmp_path,
                )
            assert helm_exc.value.code == "helm_process_stop_failed"
        elif kind == "skopeo":
            with pytest.raises(SkopeoServiceError) as skopeo_exc:
                await SkopeoRunner(tmp_path).run(
                    ("skopeo", "--version"), timeout_seconds=0.01, output_limit_bytes=32,
                )
            assert skopeo_exc.value.code == "skopeo_process_stop_failed"
            assert skopeo_retry_verdict(skopeo_exc.value) is None
        else:
            with pytest.raises(NexusServiceError) as nexus_exc:
                await NexusRunner(tmp_path).run(
                    ("skopeo", "--version"), timeout_seconds=0.01, output_limit_bytes=32,
                )
            assert nexus_exc.value.code == "nexus_process_stop_failed"

    asyncio.run(scenario())


def test_helm_stdin_is_inside_command_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()
        stdout.feed_eof()
        stderr.feed_eof()

        async def stuck() -> None:
            await asyncio.Event().wait()

        stdin = Mock(drain=stuck)
        child = Mock(stdout=stdout, stderr=stderr, stdin=stdin, wait=AsyncMock())
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
        stop = AsyncMock()
        monkeypatch.setattr(process_tree, "stop_process_tree", stop)
        with pytest.raises(HelmServiceError) as exc:
            await asyncio.wait_for(
                AsyncioHelmCommandRunner().run(
                    ("helm", "registry", "login"), timeout_seconds=0.01, output_limit_bytes=32,
                    env={}, cwd=tmp_path, stdin_bytes=b"synthetic",
                ),
                timeout=1,
            )
        assert exc.value.code == "helm_timeout"
        stdin.close.assert_called_once()
        stop.assert_awaited_once_with(child)
        child.wait.assert_not_awaited()

    asyncio.run(scenario())


def test_system_taskkill_resolution_ignores_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    system = tmp_path / "system"
    system.mkdir()
    executable = system / "taskkill.exe"
    executable.touch()

    def get_directory(buffer, size: int) -> int:
        assert size > len(str(system))
        buffer.value = str(system)
        return len(str(system))

    api = Mock(GetSystemDirectoryW=Mock(side_effect=get_directory))
    loader = Mock(return_value=api)
    monkeypatch.setattr(process_tree.ctypes, "WinDLL", loader, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "untrusted"))
    monkeypatch.setenv("SystemRoot", str(tmp_path / "untrusted"))
    assert process_tree._windows_taskkill_path() == executable
    loader.assert_called_once_with("kernel32.dll", use_last_error=True, winmode=0x00000800)


def test_missing_system_taskkill_never_falls_back_to_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = Mock(side_effect=OSError("system directory unavailable"))
    run = Mock()
    monkeypatch.setattr(process_tree, "_windows_taskkill_path", path)
    monkeypatch.setattr(process_tree.subprocess, "run", run)
    assert not process_tree._windows_taskkill_tree(1234)
    run.assert_not_called()


def test_regctl_unconfirmed_output_is_not_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()
        child = Mock(stdout=stdout, stderr=stderr, wait=AsyncMock(return_value=0), returncode=0)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))

        async def collect(stdout_task, stderr_task):
            return await process_tree.collect_process_output(
                stdout_task, stderr_task, timeout=0.01
            )

        monkeypatch.setattr("app.services.regctl_service.collect_process_output", collect)
        with pytest.raises(RegctlServiceError) as exc:
            await asyncio.wait_for(
                AsyncioCommandRunner(tmp_path).run(
                    ("regctl", "version"), timeout_seconds=0.1, output_limit_bytes=32,
                ),
                timeout=1,
            )
        assert exc.value.code == "regctl_process_stop_failed"
        assert regctl_retry_verdict(exc.value) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("group, session", [(4321, 1234), (1234, 4321)])
def test_posix_group_mismatch_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch, group: int, session: int
) -> None:
    monkeypatch.setattr(process_tree.os, "getpgid", Mock(return_value=group), raising=False)
    monkeypatch.setattr(process_tree.os, "getsid", Mock(return_value=session), raising=False)
    kill = Mock()
    monkeypatch.setattr(process_tree.os, "killpg", kill, raising=False)
    assert not process_tree._posix_kill_group(1234, 9)
    kill.assert_not_called()


def test_posix_expected_session_is_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_tree.os, "getpgid", Mock(return_value=1234), raising=False)
    monkeypatch.setattr(process_tree.os, "getsid", Mock(return_value=1234), raising=False)
    kill = Mock()
    monkeypatch.setattr(process_tree.os, "killpg", kill, raising=False)
    assert process_tree._posix_kill_group(1234, 9)
    kill.assert_called_once_with(1234, 9)


def test_reaped_posix_parent_is_not_targeted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_tree.sys, "platform", "linux")
    kill = Mock(return_value=True)
    monkeypatch.setattr(process_tree, "_posix_kill_group", kill)
    assert not process_tree.terminate_process_tree(Mock(pid=1234, returncode=0))
    kill.assert_not_called()


@pytest.mark.parametrize("fails", [False, True])
def test_repeated_cancel_does_not_detach_cleanup(fails: bool) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def cleanup() -> None:
            started.set()
            await release.wait()
            finished.set()
            if fails:
                raise process_tree.ProcessTreeStopError("stop failed")

        caller = asyncio.create_task(process_tree.finish_cleanup(cleanup()))
        await asyncio.wait_for(started.wait(), timeout=1)
        for _ in range(2):
            caller.cancel()
            await asyncio.sleep(0)
            assert not caller.done()
            assert not finished.is_set()
        release.set()
        if fails:
            with pytest.raises(process_tree.ProcessTreeStopError, match="stop failed"):
                await asyncio.wait_for(caller, timeout=1)
        else:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(caller, timeout=1)
        assert finished.is_set()

    asyncio.run(scenario())


def test_regctl_repeated_cancel_waits_for_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def scenario() -> None:
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()
        waiting = asyncio.Event()
        stopping = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def wait() -> int:
            waiting.set()
            await asyncio.Event().wait()
            return 0

        child = Mock(stdout=stdout, stderr=stderr, wait=wait, returncode=None)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))

        async def stop(_child, **_kwargs) -> None:
            stopping.set()
            await release.wait()
            child.returncode = -9
            stdout.feed_eof()
            stderr.feed_eof()
            finished.set()

        monkeypatch.setattr("app.services.regctl_service.stop_process_tree", stop)
        caller = asyncio.create_task(
            AsyncioCommandRunner(tmp_path).run(
                ("regctl", "version"), timeout_seconds=30, output_limit_bytes=32,
            )
        )
        await asyncio.wait_for(waiting.wait(), timeout=1)
        caller.cancel()
        await asyncio.wait_for(stopping.wait(), timeout=1)
        caller.cancel()
        await asyncio.sleep(0)
        assert not caller.done()
        assert not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, timeout=1)
        assert finished.is_set()

    asyncio.run(scenario())

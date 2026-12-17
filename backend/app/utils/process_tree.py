"""Cross-platform teardown of a child process and its descendants.

Timeout and cancellation must actually stop the transport tool *and* the
helpers it spawns (Skopeo/regctl/helm fork children that keep stdout/stderr
pipes open, which would otherwise block the drain readers forever).

* POSIX: the child is started with ``start_new_session=True`` (its own process
  group) so ``os.killpg`` reaches every descendant at once.
* Windows: ``start_new_session`` does not create a group usable by
  ``killpg``. ``taskkill /T /F`` walks the parent/child tree via the OS and
  requests termination. Its exit code must be checked. Neither the command
  nor a successful parent wait proves ownership or exit of every descendant.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys


class ProcessTreeStopError(RuntimeError):
    """The runner could not confirm termination and reap of its child."""


def _kill_signal() -> int:
    """Return the platform's force-kill signal value.

    ``SIGKILL`` does not exist on Windows; resolving it lazily keeps module
    import working there (the tree kill is done by ``taskkill`` instead).
    """
    return getattr(signal, "SIGKILL", 9)


def _posix_kill_group(pid: int, sig: int) -> bool:
    try:
        os.killpg(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _windows_taskkill_tree(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def terminate_process_tree(
    process: asyncio.subprocess.Process,
    sig: int | None = None,
) -> bool:
    """Terminate ``process`` and every descendant.

    Returns ``True`` when a group/tree signal was delivered. On Windows the
    whole tree is killed with ``taskkill /T /F`` regardless of ``sig``; on
    POSIX ``sig`` is sent to the process group.
    """
    pid = getattr(process, "pid", None)
    if pid is None:
        # No process group/tree to signal (e.g. a test double without a pid).
        # Fall back to killing the process object itself so teardown still
        # terminates it instead of leaving a caller blocked on ``process.wait()``.
        kill = getattr(process, "kill", None)
        if callable(kill):
            kill()
            return True
        return False
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        # A reaped parent PID is not an ownership token. Do not send a new
        # taskkill request for it. Stronger OS containment is tracked in #691.
        if process.returncode is not None:
            return False
        return _windows_taskkill_tree(pid)
    return _posix_kill_group(pid, _kill_signal() if sig is None else sig)


async def _force_and_reap(
    process: asyncio.subprocess.Process, sig: int, timeout: float
) -> None:
    if not terminate_process_tree(process, sig):
        raise ProcessTreeStopError("process tree termination request failed")
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except (TimeoutError, ProcessLookupError) as exc:
        raise ProcessTreeStopError("child termination could not be confirmed") from exc


async def stop_process_tree(
    process: asyncio.subprocess.Process,
    *,
    sig: int | None = None,
    escalate_after: float = 0.0,
    hard_sig: int | None = None,
    reap_timeout: float = 10.0,
) -> None:
    """Request termination and bound the wait for the direct child.

    A failed tree signal or reap is an explicit error, not a successful stop.
    On POSIX a graceful signal may be tried before escalation. Windows uses a
    forceful taskkill request. This is not a process-containment guarantee:
    PID reuse, escaped descendants and executable ownership still require
    platform-specific lifecycle controls (#691).
    """
    if not 0 < reap_timeout < float("inf"):
        raise ValueError("reap_timeout must be finite and positive")
    hard_sig = _kill_signal() if hard_sig is None else hard_sig
    if escalate_after > 0 and sys.platform != "win32":
        delivered = terminate_process_tree(process, _kill_signal() if sig is None else sig)
        if delivered:
            try:
                await asyncio.wait_for(process.wait(), timeout=escalate_after)
                return
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                await _force_and_reap(process, hard_sig, reap_timeout)
                raise
            except ProcessLookupError as exc:
                raise ProcessTreeStopError("child termination could not be confirmed") from exc
    await _force_and_reap(process, hard_sig, reap_timeout)


async def collect_process_output(
    stdout_task: asyncio.Task[str],
    stderr_task: asyncio.Task[str],
    *,
    timeout: float = 5.0,
) -> tuple[str, str]:
    """Bound pipe drain independently of direct child exit."""
    tasks = (stdout_task, stderr_task)
    try:
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            raise ProcessTreeStopError("process output drain did not complete")
        if any(task.cancelled() for task in tasks):
            raise ProcessTreeStopError("process output drain was cancelled")
        try:
            return stdout_task.result(), stderr_task.result()
        except Exception as exc:
            raise ProcessTreeStopError("process output drain failed") from exc
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
            elif not task.cancelled():
                task.exception()


async def stop_and_collect(
    process: asyncio.subprocess.Process,
    stdout_task: asyncio.Task[str],
    stderr_task: asyncio.Task[str],
) -> None:
    """Stop the child and require bounded pipe EOF on cancellation."""
    try:
        await stop_process_tree(process)
        await collect_process_output(stdout_task, stderr_task)
    finally:
        for task in (stdout_task, stderr_task):
            if not task.done():
                task.cancel()
            elif not task.cancelled():
                task.exception()

"""Cross-platform teardown of a child process and its descendants.

Timeout and cancellation must actually stop the transport tool *and* the
helpers it spawns (Skopeo/regctl/helm fork children that keep stdout/stderr
pipes open, which would otherwise block the drain readers forever).

* POSIX: the child is started with ``start_new_session=True`` (its own process
  group) so ``os.killpg`` reaches every descendant at once.
* Windows: ``start_new_session`` does not create a group usable by
  ``killpg``. ``taskkill /T /F`` walks the parent/child tree via the OS and
  terminates it, which is the only reliable tree kill available from Python's
  standard library without extra dependencies.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys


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
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
        return True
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
    if sys.platform == "win32":
        return _windows_taskkill_tree(pid)
    return _posix_kill_group(pid, _kill_signal() if sig is None else sig)


async def stop_process_tree(
    process: asyncio.subprocess.Process,
    *,
    sig: int | None = None,
    escalate_after: float = 0.0,
    hard_sig: int | None = None,
) -> None:
    """Terminate the process tree, optionally escalating, and reap the child.

    ``escalate_after`` > 0 first delivers ``sig`` (e.g. ``SIGINT`` for a clean
    regctl abort), waits up to that many seconds, then force-kills the tree.
    The hard kill always runs when the graceful wait does not finish, even if
    the group signal could not be delivered, so the child can never survive the
    teardown (and the awaiting caller can never hang). Cancelling the caller is
    honoured: the tree is force-killed and the cancellation is re-raised.
    """
    hard_sig = _kill_signal() if hard_sig is None else hard_sig
    if escalate_after > 0 and sys.platform != "win32":
        terminate_process_tree(process, _kill_signal() if sig is None else sig)
        try:
            await asyncio.wait_for(process.wait(), escalate_after)
            return
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            terminate_process_tree(process, hard_sig)
            with contextlib.suppress(ProcessLookupError):
                await process.wait()
            raise
        terminate_process_tree(process, hard_sig)
    else:
        terminate_process_tree(process, hard_sig)
    with contextlib.suppress(ProcessLookupError):
        await process.wait()

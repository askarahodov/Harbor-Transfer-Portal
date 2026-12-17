"""Real OS qualification with synthetic child processes; no release binaries.

Run on isolated Linux/Windows CI. No network, credentials, elevation or
image-name-wide kills. Ordinary descendants only, not detached containment.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.utils.process_tree import stop_process_tree  # noqa: E402

SLEEP = "import time; time.sleep(60)"
PARENT = (
    "import subprocess, sys, time; "
    "child = subprocess.Popen([sys.executable, '-c', " + repr(SLEEP) + "]); "
    "print(child.pid, flush=True); time.sleep(60)"
)


class DescendantIdentity:
    """Observe the original process rather than only the presence of its PID."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.handle = None
        self.kernel32 = None
        self.start_time = None
        if sys.platform == "win32":
            from ctypes import wintypes

            self.kernel32 = ctypes.WinDLL(
                "kernel32.dll", use_last_error=True, winmode=0x00000800
            )
            self.kernel32.OpenProcess.argtypes = [
                wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
            ]
            self.kernel32.OpenProcess.restype = wintypes.HANDLE
            self.kernel32.WaitForSingleObject.argtypes = [
                wintypes.HANDLE, wintypes.DWORD
            ]
            self.kernel32.WaitForSingleObject.restype = wintypes.DWORD
            self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self.kernel32.CloseHandle.restype = wintypes.BOOL
            # SYNCHRONIZE only: observation handle cannot kill anything.
            self.handle = self.kernel32.OpenProcess(0x00100000, False, pid)
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
        elif sys.platform == "linux":
            state, self.start_time = self._linux_stat()
            if state == "Z":
                raise RuntimeError("descendant already exited before test")
        else:
            raise RuntimeError("unsupported qualification OS")

    def _linux_stat(self) -> tuple[str, str]:
        text = Path(f"/proc/{self.pid}/stat").read_text(encoding="utf-8")
        fields = text[text.rindex(")") + 2:].split()
        # Fields 3 (state) and 22 (starttime).
        return fields[0], fields[19]

    def alive(self) -> bool:
        if self.kernel32 is not None:
            result = self.kernel32.WaitForSingleObject(self.handle, 0)
            if result == 0:
                return False
            if result == 258:
                return True
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            state, start_time = self._linux_stat()
        except FileNotFoundError:
            return False
        return start_time == self.start_time and state not in {"Z", "X", "x"}

    def close(self) -> None:
        if self.kernel32 is not None and self.handle:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None


async def wait_descendant_exit(identity: DescendantIdentity) -> None:
    async with asyncio.timeout(5):
        while identity.alive():
            await asyncio.sleep(0.05)


async def direct_cleanup(process: asyncio.subprocess.Process) -> None:
    # Only the direct child handle is used for cleanup; no image-name kills.
    # All fixtures also self-exit in 60 s on an isolated runner.
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        pass


async def main() -> None:
    if sys.platform not in {"linux", "win32"}:
        raise RuntimeError("unsupported qualification OS")
    sentinel = await asyncio.create_subprocess_exec(
        sys.executable, "-c", SLEEP,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    parent = None
    identity = None
    try:
        parent = await asyncio.create_subprocess_exec(
            sys.executable, "-c", PARENT,
            stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if parent.stdout is None:
            raise RuntimeError("fixture stdout missing")
        line = await asyncio.wait_for(parent.stdout.readline(), timeout=10)
        descendant_pid = int(line.strip())
        if descendant_pid in {os.getpid(), parent.pid, sentinel.pid}:
            raise RuntimeError("invalid fixture identity")
        identity = DescendantIdentity(descendant_pid)
        if not identity.alive() or sentinel.returncode is not None:
            raise RuntimeError("fixtures did not start")

        await stop_process_tree(parent, reap_timeout=10)
        await wait_descendant_exit(identity)
        if parent.returncode is None:
            raise RuntimeError("direct child exit was not confirmed")
        if await asyncio.wait_for(parent.stdout.read(), timeout=5) != b"":
            raise RuntimeError("unexpected fixture output")
        if sentinel.returncode is not None:
            raise RuntimeError("unrelated control process was terminated")
        print(
            f"PASS {sys.platform}: parent and original descendant exited; "
            "pipe EOF observed; independent control process still running",
            flush=True,
        )
    finally:
        if identity is not None:
            identity.close()
        if parent is not None:
            await direct_cleanup(parent)
        await direct_cleanup(sentinel)


if __name__ == "__main__":
    asyncio.run(main())

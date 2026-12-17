"""Windows Job Object feasibility test (#691), not a production launcher.

Only cooperative synthetic fixtures. Assignment happens before releasing
a stdin barrier, not atomically at process creation. No real transfer tool,
credentials, privileges, registry access or PID-based termination.
"""

from __future__ import annotations

import asyncio
import ctypes
import subprocess
import sys
from ctypes import wintypes

from qualify_process_tree_os import (
    DescendantIdentity,
    direct_cleanup,
    wait_descendant_exit,
)

SLEEP = "import time; time.sleep(60)"
PARENT = (
    "import subprocess, sys; "
    "assert sys.stdin.readline().strip() == 'start'; "
    "child = subprocess.Popen([sys.executable, '-c', " + repr(SLEEP) + "], "
    "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
    "stderr=subprocess.DEVNULL, close_fds=True, "
    "creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS); "
    "print(child.pid, flush=True)"
)


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong)
        for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicLimits),
        ("IoInfo", IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


class TestJob:
    """One unnamed, non-inheritable job handle; no breakaway flags."""

    def __init__(self) -> None:
        self.api = ctypes.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": (
                [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD],
                wintypes.BOOL,
            ),
            "OpenProcess": (
                [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE,
            ),
            "AssignProcessToJobObject": (
                [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL,
            ),
            "IsProcessInJob": (
                [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)],
                wintypes.BOOL,
            ),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.api, name)
            fn.argtypes = args
            fn.restype = result
        self.handle = checked(self.api.CreateJobObjectW(None, None))
        try:
            limits = ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            checked(self.api.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ))
        except BaseException:
            self.close()
            raise

    def assign(self, pid: int) -> None:
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION
        process = checked(self.api.OpenProcess(0x1101, False, pid))
        try:
            checked(self.api.AssignProcessToJobObject(self.handle, process))
            member = wintypes.BOOL()
            checked(self.api.IsProcessInJob(process, self.handle, ctypes.byref(member)))
            if not member.value:
                raise RuntimeError("assignment was not confirmed")
        finally:
            checked(self.api.CloseHandle(process))

    def close(self) -> None:
        if self.handle:
            checked(self.api.CloseHandle(self.handle))
            self.handle = None


async def main() -> None:
    if sys.platform != "win32":
        raise RuntimeError("Windows-only test")
    job = TestJob()
    sentinel = None
    parent = None
    identity = None
    try:
        sentinel = await asyncio.create_subprocess_exec(
            sys.executable, "-c", SLEEP,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        parent = await asyncio.create_subprocess_exec(
            sys.executable, "-c", PARENT,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if parent.stdin is None or parent.stdout is None:
            raise RuntimeError("fixture pipes missing")
        job.assign(parent.pid)
        parent.stdin.write(b"start\n")
        await asyncio.wait_for(parent.stdin.drain(), timeout=5)
        parent.stdin.close()
        line = await asyncio.wait_for(parent.stdout.readline(), timeout=10)
        pid = int(line.strip())
        if pid in {parent.pid, sentinel.pid}:
            raise RuntimeError("invalid descendant identity")
        identity = DescendantIdentity(pid)
        if await asyncio.wait_for(parent.wait(), timeout=10) != 0:
            raise RuntimeError("fixture parent failed")
        if not identity.alive() or sentinel.returncode is not None:
            raise RuntimeError("descendant or independent control exited prematurely")

        # Parent has exited; the detached descendant must still belong to job.
        # Close only our job handle. No taskkill, PID signal or process-name scan.
        job.close()
        await wait_descendant_exit(identity)
        if sentinel.returncode is not None:
            raise RuntimeError("independent control process was terminated")
        print(
            "PASS Windows Job Object: detached descendant survived parent exit, "
            "then exited on last job handle close; independent control alive",
            flush=True,
        )
    finally:
        job.close()
        if identity is not None:
            identity.close()
        if parent is not None:
            await direct_cleanup(parent)
        if sentinel is not None:
            await direct_cleanup(sentinel)


if __name__ == "__main__":
    asyncio.run(main())

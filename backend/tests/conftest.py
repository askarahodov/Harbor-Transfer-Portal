from __future__ import annotations

import faulthandler
import os
import sys
import threading

import pytest

from app.config import Settings


# Per-test watchdog: a hung test must fail fast (with a stack dump) instead of
# blocking the whole CI job until the runner is cancelled. pytest-timeout is not
# a dependency here, so this is a dependency-free equivalent. Set
# HTP_TEST_TIMEOUT_SECONDS=0 to disable, or raise the limit for a slow module.
_DEFAULT_TEST_TIMEOUT = 180.0


def _test_timeout_seconds() -> float:
    try:
        return float(os.environ.get("HTP_TEST_TIMEOUT_SECONDS", _DEFAULT_TEST_TIMEOUT))
    except ValueError:
        return _DEFAULT_TEST_TIMEOUT


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    timeout = _test_timeout_seconds()
    if timeout <= 0:
        yield
        return

    finished = threading.Event()

    def _watchdog() -> None:
        if finished.wait(timeout):
            return
        # Dump every thread's stack so the hung frame is visible in CI logs, then
        # hard-exit: a hung worker thread cannot be unwound safely from here, and
        # pytest would otherwise wait on it forever.
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        sys.stderr.write(
            f"\n[watchdog] test exceeded {timeout:.0f}s and was aborted: "
            f"{item.nodeid}\n"
        )
        sys.stderr.flush()
        os._exit(3)

    thread = threading.Thread(target=_watchdog, name="htp-test-watchdog", daemon=True)
    thread.start()
    try:
        yield
    finally:
        finished.set()


@pytest.fixture(autouse=True)
def _isolate_settings_from_repository_dotenv() -> None:
    """Keep tests independent from a developer's local REPOSITORY_ROOT/.env.

    Settings reads REPOSITORY_ROOT/.env regardless of the current working
    directory, so a local bootstrap file can leak non-secret defaults (for
    example IMPORT_ALLOW_OVERWRITE, path roots, contour) into assertions.
    Tests that need specific values still pass explicit keyword arguments.
    """
    if "env_file" not in Settings.model_config:
        return
    original = Settings.model_config["env_file"]
    Settings.model_config["env_file"] = None
    try:
        yield
    finally:
        Settings.model_config["env_file"] = original
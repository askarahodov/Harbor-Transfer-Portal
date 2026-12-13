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
        # A hung test must not block the CI job until the runner is cancelled.
        # Write the hung test id and a full thread dump straight to fd 2 (the raw
        # stderr fd, independent of pytest capture) so it always reaches the CI
        # log, then hard-exit (a stuck worker thread cannot be unwound safely).
        header = (
            f"\n[watchdog] test exceeded {timeout:.0f}s and was aborted: {item.nodeid}\n"
        ).encode()
        try:
            # fd 1 (stdout) is what the runner captures as the pytest progress
            # stream, so the hung test id is always visible even when the raw
            # stderr dump is dropped on a hard exit.
            os.write(1, header)
            os.write(2, header)
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            sys.stderr.flush()
        finally:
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
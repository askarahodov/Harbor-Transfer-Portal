"""Unit and integration tests for bounded Registry retry/backoff (#641)."""

from __future__ import annotations

import asyncio
import random
import ssl
from datetime import UTC, datetime

import httpx
import pytest

from app.services import retry_policy
from app.services.harbor_client import HarborClient, HarborClientError
from app.services.nexus_helm_http import (
    NexusHelmHttpError,
    helm_retry_verdict,
)
from app.services.retry_policy import (
    RetryBudget,
    RetryOutcome,
    RetryPolicy,
    classify_message,
    is_retryable_message,
    is_retryable_status,
    next_retry_at,
    parse_retry_after,
)
from app.services.skopeo_service import SkopeoServiceError, skopeo_retry_verdict

_REAL_SLEEP = asyncio.sleep


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(retry_policy.asyncio, "sleep", fake_sleep)
    return sleeps


def test_backoff_grows_jitters_and_is_capped() -> None:
    policy = RetryPolicy(base_delay=1.0, max_delay=8.0)
    rng = random.Random(1)
    values = [policy.delay_for(attempt, rng=rng) for attempt in (1, 2, 3, 4, 5)]
    # Bounds: full jitter picks from [cap/2, cap]; cap doubles then saturates.
    assert 0.5 <= values[0] <= 1.0
    assert 1.0 <= values[1] <= 2.0
    assert 2.0 <= values[2] <= 4.0
    assert 4.0 <= values[3] <= 8.0
    assert 4.0 <= values[4] <= 8.0
    assert all(value <= policy.max_delay for value in values)
    assert values[4] >= values[0]


def test_backoff_has_jitter_for_same_attempt() -> None:
    policy = RetryPolicy(base_delay=1.0, max_delay=8.0)
    samples = {policy.delay_for(3, rng=random.Random(seed)) for seed in range(20)}
    assert len(samples) > 1
    assert all(2.0 <= value <= 4.0 for value in samples)


def test_zero_base_delay_disables_backoff() -> None:
    policy = RetryPolicy(base_delay=0.0, max_delay=0.0)
    assert policy.delay_for(1) == 0.0
    assert policy.delay_for(4) == 0.0


def test_retry_after_is_respected_and_capped() -> None:
    policy = RetryPolicy(base_delay=0.5, max_delay=8.0, retry_after_cap=30.0)
    retry_after_delay = policy.delay_for(1, retry_after=5, rng=random.Random(1))
    assert 5.0 <= retry_after_delay <= min(policy.max_delay, policy.retry_after_cap)
    assert policy.delay_for(1, retry_after=600) == policy.max_delay



def test_parse_retry_after_accepts_delta_only() -> None:
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after("  3 ") == 3.0
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") is None
    assert parse_retry_after(None) is None
    assert parse_retry_after("-1") is None


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 599])
def test_retryable_statuses(status: int) -> None:
    assert is_retryable_status(status)


@pytest.mark.parametrize("status", [200, 400, 401, 403, 404, 409, 422])
def test_non_retryable_statuses(status: int) -> None:
    assert not is_retryable_status(status)


@pytest.mark.parametrize(
    "message",
    [
        "Get https://harbor: i/o timeout",
        "connection reset by peer",
        "dial tcp: connect: connection refused",
        "Temporary failure in name resolution",
        "received unexpected HTTP status: 503 Service Unavailable",
        "GET ... status code: 429",
        "context deadline exceeded",
    ],
)
def test_transient_messages_are_retryable(message: str) -> None:
    assert is_retryable_message(message)
    assert classify_message(message) is RetryOutcome.RETRYABLE


@pytest.mark.parametrize(
    "message",
    [
        "unauthorized: authentication required",
        "authentication required: status 401",
        "status: 403",
        "status code: 401",
        "status code: 403: forbidden",
        "manifest unknown: not found",
        "status code: 404",
        "x509: certificate signed by unknown authority",
        "tls: failed to verify certificate: x509: certificate has expired",
        "instructed to preserve digests but manifest has different digest",
        "",
    ],
)
def test_fatal_messages_are_not_retryable(message: str) -> None:
    assert not is_retryable_message(message)


def test_tls_error_wins_over_transient_phrase() -> None:
    message = "Get https://harbor: i/o timeout after x509: certificate signed by unknown authority"
    assert classify_message(message) is RetryOutcome.FATAL


def test_explicit_fatal_status_wins_over_transient_phrase() -> None:
    message = "connection reset by peer while fetching status code: 401"
    assert classify_message(message) is RetryOutcome.FATAL


def test_next_retry_at_uses_utc_now() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert next_retry_at(2.5, now=now) == datetime(2026, 1, 1, 0, 0, 2, 500000, tzinfo=UTC)


class _Transient(Exception):
    def __init__(self, message: str = "temporary", *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _classify_transient(exc: BaseException) -> tuple[str, str] | None:
    if isinstance(exc, _Transient):
        return "registry_unavailable", str(exc)
    return None


def test_budget_retries_until_success(_no_real_sleep: list[float]) -> None:
    policy = RetryPolicy(max_attempts=3, base_delay=1.0, max_delay=4.0)
    calls = {"count": 0}

    async def operation() -> str:
        calls["count"] += 1
        if calls["count"] < 3:
            raise _Transient()
        return "ok"

    result = asyncio.run(
        RetryBudget(policy).run(operation, classify=_classify_transient, name="test")
    )
    assert result == "ok"
    assert calls["count"] == 3
    assert len(_no_real_sleep) == 2


def test_budget_exhaustion_reraises_original_error(_no_real_sleep: list[float]) -> None:
    policy = RetryPolicy(max_attempts=3, base_delay=1.0, max_delay=4.0)
    calls = {"count": 0}
    original = _Transient("still down")

    async def operation() -> str:
        calls["count"] += 1
        raise original

    with pytest.raises(_Transient) as captured:
        asyncio.run(
            RetryBudget(policy).run(operation, classify=_classify_transient, name="test")
        )
    assert captured.value is original
    assert calls["count"] == 3


def test_budget_stops_when_backoff_would_exceed_budget(
    _no_real_sleep: list[float],
) -> None:
    policy = RetryPolicy(max_attempts=10, base_delay=4.0, max_delay=8.0, budget=5.0)
    calls = {"count": 0}

    async def operation() -> str:
        calls["count"] += 1
        raise _Transient()

    with pytest.raises(_Transient):
        asyncio.run(
            RetryBudget(policy).run(operation, classify=_classify_transient, name="test")
        )
    # First backoff is 2..4s, second would exceed the 5s budget.
    assert calls["count"] == 2


def test_budget_does_not_retry_fatal_errors(_no_real_sleep: list[float]) -> None:
    policy = RetryPolicy(max_attempts=5)
    calls = {"count": 0}

    async def operation() -> str:
        calls["count"] += 1
        raise ValueError("fatal")

    with pytest.raises(ValueError):
        asyncio.run(
            RetryBudget(policy).run(operation, classify=_classify_transient, name="test")
        )
    assert calls["count"] == 1
    assert _no_real_sleep == []


def test_cancellation_interrupts_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = RetryPolicy(max_attempts=5, base_delay=1.0, max_delay=4.0)
    calls = {"count": 0}
    started = asyncio.Event()

    real_sleep = _REAL_SLEEP

    async def blocking_sleep(delay: float) -> None:
        started.set()
        await real_sleep(3600)

    monkeypatch.setattr(retry_policy.asyncio, "sleep", blocking_sleep)

    async def operation() -> str:
        calls["count"] += 1
        raise _Transient()

    async def scenario() -> None:
        task = asyncio.create_task(
            RetryBudget(policy).run(operation, classify=_classify_transient, name="test")
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert calls["count"] == 1


def test_retry_after_used_by_budget(_no_real_sleep: list[float]) -> None:
    policy = RetryPolicy(max_attempts=2, base_delay=0.1, max_delay=8.0)
    calls = {"count": 0}

    async def operation() -> str:
        calls["count"] += 1
        if calls["count"] == 1:
            raise _Transient(retry_after=3.0)
        return "ok"

    asyncio.run(
        RetryBudget(policy).run(operation, classify=_classify_transient, name="test")
    )
    assert _no_real_sleep == [3.0]


def test_semaphore_bounds_concurrency() -> None:
    policy = RetryPolicy(max_attempts=1, max_concurrent=2)
    budget = RetryBudget(policy, semaphore=asyncio.Semaphore(2))
    peak = {"active": 0, "max": 0}

    async def operation() -> str:
        peak["active"] += 1
        peak["max"] = max(peak["max"], peak["active"])
        await asyncio.sleep(0)
        peak["active"] -= 1
        return "ok"

    async def scenario() -> None:
        await asyncio.gather(
            *(budget.run(operation, classify=_classify_transient, name="test") for _ in range(6))
        )

    asyncio.run(scenario())
    assert peak["max"] <= 2


def test_policy_rejects_invalid_limits() -> None:
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        RetryPolicy(base_delay=2.0, max_delay=1.0)


def _skopeo_error(code: str, message: str) -> SkopeoServiceError:
    return SkopeoServiceError(code, message)


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("skopeo_registry_connect_timeout", "истекло время ожидания"),
        ("skopeo_registry_connection_failed", "connection reset by peer"),
        ("skopeo_command_failed", "received unexpected HTTP status: 503"),
    ],
)
def test_skopeo_verdict_retries_transient(code: str, message: str) -> None:
    assert skopeo_retry_verdict(_skopeo_error(code, message)) is not None


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("skopeo_auth_failed", "unauthorized: authentication required"),
        ("skopeo_tls_failed", "x509: certificate signed by unknown authority"),
        ("skopeo_digest_mismatch", "Digest в TARGET Harbor не совпадает"),
        ("skopeo_not_found", "manifest unknown"),
        ("skopeo_command_failed", "status code: 404"),
    ],
)
def test_skopeo_verdict_keeps_fatal(code: str, message: str) -> None:
    assert skopeo_retry_verdict(_skopeo_error(code, message)) is None


def test_skopeo_verdict_ignores_foreign_exceptions() -> None:
    assert skopeo_retry_verdict(ValueError("boom")) is None


def test_helm_verdict_requires_transient_flag() -> None:
    assert helm_retry_verdict(NexusHelmHttpError("helm_index_unavailable", "x")) is None
    assert (
        helm_retry_verdict(NexusHelmHttpError("helm_index_unavailable", "x", retryable=True))
        is not None
    )
    assert (
        helm_retry_verdict(NexusHelmHttpError("helm_digest_mismatch", "x", retryable=True))
        is None
    )


def _harbor_client(handler, policy: RetryPolicy | None = None) -> HarborClient:
    return HarborClient(
        base_url="https://harbor.example.test",
        transport=httpx.MockTransport(handler),
        retry_policy=policy or RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.02),
    )


def test_harbor_client_retries_503_then_succeeds() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] < 3:
            return httpx.Response(503, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"harbor_version": "v2"})

    with _harbor_client(handler) as client:
        info = client.system_info()
    assert info.harbor_version == "v2"
    assert calls["count"] == 3


def test_harbor_client_does_not_retry_401_or_404() -> None:
    for status, code in ((401, "unauthorized"), (404, "not_found")):
        calls = {"count": 0}

        def handler(
            request: httpx.Request, status: int = status, counter: dict = calls
        ) -> httpx.Response:
            counter["count"] += 1
            return httpx.Response(status)

        with _harbor_client(handler) as client:
            with pytest.raises(HarborClientError) as error:
                client.system_info()
        assert error.value.code == code
        assert calls["count"] == 1


def test_harbor_client_exhaustion_keeps_original_code() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(503)

    with _harbor_client(
        handler, RetryPolicy(max_attempts=2, base_delay=0.01, max_delay=0.02)
    ) as client:
        with pytest.raises(HarborClientError) as error:
            client.system_info()
    assert error.value.code == "harbor_unavailable"
    assert error.value.status_code == 503
    assert calls["count"] == 2


def test_harbor_client_does_not_retry_tls_failure() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise httpx.ConnectError("certificate verify failed")

    with _harbor_client(handler) as client:
        with pytest.raises(HarborClientError) as error:
            client.system_info()
    assert error.value.code == "tls_failed"
    assert calls["count"] == 1


def test_harbor_client_retries_connect_timeout() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ConnectTimeout("connect timed out")
        return httpx.Response(200, json={})

    with _harbor_client(handler) as client:
        client.system_info()
    assert calls["count"] == 2


def test_tls_error_helper_detects_ssl_cause() -> None:
    from app.services.harbor_client import _is_tls_error

    exc = httpx.ConnectError("boom")
    exc.__cause__ = ssl.SSLCertVerificationError("bad cert")
    assert _is_tls_error(exc)
    assert not _is_tls_error(httpx.ConnectError("connection refused"))


def test_harbor_retry_after_header_is_propagated() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json={})

    with _harbor_client(handler) as client:
        client.system_info()
    assert calls["count"] == 2


class _ScriptedRunner:
    def __init__(self, results):
        self.results = list(results)
        self.argv_calls: list[tuple[str, ...]] = []

    async def run(self, argv, *, timeout_seconds, output_limit_bytes, redact_values=()):
        self.argv_calls.append(tuple(argv))
        return self.results.pop(0)


def _skopeo_service(monkeypatch: pytest.MonkeyPatch, runner, tmp_path):
    from app.services.skopeo_service import CommandResult, SkopeoService

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(retry_policy.asyncio, "sleep", fake_sleep)
    service = SkopeoService.__new__(SkopeoService)
    service.runner = runner
    service.retry_policy = RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.02)
    service._retry_semaphore = asyncio.Semaphore(2)
    service.progress = None
    service.settings = type(
        "S", (), {"skopeo_timeout_seconds": 5, "skopeo_output_limit_bytes": 4096}
    )()
    security = type(
        "Sec", (), {"redact_values": (), "auth_file": None, "cert_dir": None}
    )()
    return service, sleeps, security, CommandResult


def test_skopeo_copy_retries_transient_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.services.skopeo_service import CommandResult

    runner = _ScriptedRunner(
        [
            CommandResult(1, "", "dial tcp: connect: connection refused"),
            CommandResult(0, "", ""),
        ]
    )
    service, sleeps, security, _ = _skopeo_service(monkeypatch, runner, tmp_path)
    result = asyncio.run(service._run_network(("skopeo", "copy", "a", "b"), security))
    assert result.returncode == 0
    assert len(runner.argv_calls) == 2
    assert len(sleeps) == 1


def test_skopeo_copy_exhaustion_keeps_connection_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.services.skopeo_service import CommandResult, SkopeoServiceError

    runner = _ScriptedRunner(
        [CommandResult(1, "", "dial tcp: connect: connection refused")] * 3
    )
    service, _, security, _ = _skopeo_service(monkeypatch, runner, tmp_path)
    with pytest.raises(SkopeoServiceError) as error:
        asyncio.run(service._run_network(("skopeo", "copy", "a", "b"), security))
    assert error.value.code == "skopeo_registry_connection_failed"
    assert len(runner.argv_calls) == 3


def test_skopeo_copy_does_not_retry_auth_or_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.services.skopeo_service import CommandResult, SkopeoServiceError

    for stderr, code in (
        ("unauthorized: authentication required", "skopeo_auth_failed"),
        ("instructed to preserve digests", "skopeo_digest_preservation_failed"),
        ("x509: certificate signed by unknown authority", "skopeo_tls_failed"),
        ("manifest unknown: not found", "skopeo_not_found"),
    ):
        runner = _ScriptedRunner([CommandResult(1, "", stderr)])
        service, _, security, _ = _skopeo_service(monkeypatch, runner, tmp_path)
        with pytest.raises(SkopeoServiceError) as error:
            asyncio.run(service._run_network(("skopeo", "copy", "a", "b"), security))
        assert error.value.code == code
        assert len(runner.argv_calls) == 1


def test_skopeo_cancel_aborts_retry_before_next_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    real_sleep = _REAL_SLEEP
    started = asyncio.Event()

    async def blocking_sleep(delay: float) -> None:
        started.set()
        await real_sleep(3600)

    class FailingRunner:
        def __init__(self) -> None:
            self.calls = 0

        async def run(self, argv, *, timeout_seconds, output_limit_bytes, redact_values=()):
            from app.services.skopeo_service import CommandResult

            self.calls += 1
            return CommandResult(1, "", "connection reset by peer")

    runner = FailingRunner()
    service, _, security, _ = _skopeo_service(monkeypatch, runner, tmp_path)
    monkeypatch.setattr(retry_policy.asyncio, "sleep", blocking_sleep)

    async def scenario() -> None:
        task = asyncio.create_task(
            service._run_network(("skopeo", "copy", "a", "b"), security)
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    # One attempt ran, the cancellable backoff owned the wait, no retry started.
    assert runner.calls == 1


def test_asyncio_runner_terminates_child_on_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from app.services.skopeo_service import AsyncioCommandRunner
    from app.utils import process_tree

    killed: list[int] = []
    observed: dict[str, asyncio.Future] = {}
    original_exec = asyncio.create_subprocess_exec

    async def fake_exec(*args, **kwargs):
        process = await original_exec("sleep", "30", *args[1:], **kwargs)
        observed["process"] = process
        return process

    original_terminate = process_tree.terminate_process_tree

    def terminate(process, sig=None) -> bool:
        killed.append(process.pid)
        return original_terminate(process, sig)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(process_tree, "terminate_process_tree", terminate)

    async def scenario() -> None:
        runner = AsyncioCommandRunner(tmp_path)
        task = asyncio.create_task(
            runner.run(("skopeo", "--version"), timeout_seconds=30, output_limit_bytes=128)
        )
        while "process" not in observed:
            await _REAL_SLEEP(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert observed["process"].returncode is not None

    asyncio.run(scenario())
    assert killed == [observed["process"].pid]

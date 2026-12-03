"""Bounded retry/backoff for transient Registry network failures (#641).

One policy is shared by the Harbor HTTP client, Skopeo image copy and Helm
pull/push. Only genuinely transient failures are retried: connect/read
timeouts, connection reset/refused, temporary DNS failures, HTTP 429 and
HTTP 5xx. Authentication, authorization, not-found, malformed payloads, digest
mismatches, TLS certificate validation errors and target conflicts are never
retried.

Delays grow exponentially with full jitter and are capped by ``max_delay``.
The whole retry sequence shares one ``budget`` (wall-clock seconds spent in
backoff), and an ``asyncio.Semaphore`` bounds how many retry sequences run at
once so a transient outage cannot turn into a retry storm. Cancellation
(``asyncio.CancelledError``) is never swallowed: it interrupts the backoff and
is propagated to the caller, which owns child-process teardown.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from app.utils.logging import redact_log_text

logger = logging.getLogger(__name__)

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_DELAY_SECONDS = 0.5
DEFAULT_MAX_DELAY_SECONDS = 8.0
DEFAULT_BUDGET_SECONDS = 20.0
DEFAULT_MAX_CONCURRENT_RETRIES = 2
DEFAULT_RETRY_AFTER_CAP_SECONDS = 30.0

_TLS_MARKERS = (
    "certificate verify failed",
    "certificate has expired",
    "certificate is not trusted",
    "self-signed certificate",
    "x509:",
    "tls handshake",
    "tls: failed to verify",
    "ssl: certificate_verify_failed",
)
_TRANSIENT_MARKERS = (
    "i/o timeout",
    "connection timed out",
    "connect: operation timed out",
    "context deadline exceeded",
    "context canceled",
    "connection reset by peer",
    "connection reset",
    "connection refused",
    "connect: connection refused",
    "no route to host",
    "network is unreachable",
    "temporary failure in name resolution",
    "name or service not known",
    "server misbehaving",
    "tls handshake timeout",
    "unexpected eof",
    "http2: server sent goaway",
    "got a 429",
    "status code: 429",
    "status code: 500",
    "status code: 502",
    "status code: 503",
    "status code: 504",
    "too many requests",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
)
_HTTP_STATUS_PATTERN = re.compile(
    r"\b(?:(?:http|unexpected http|server)\s+)?status(?:\s+code)?:?\s*(\d{3})\b", re.IGNORECASE
)
_RETRY_AFTER_DELTA_PATTERN = re.compile(r"^\s*(\d+)\s*$")


class RetryOutcome(StrEnum):
    RETRYABLE = "retryable"
    FATAL = "fatal"


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_delay: float = DEFAULT_BASE_DELAY_SECONDS
    max_delay: float = DEFAULT_MAX_DELAY_SECONDS
    budget: float = DEFAULT_BUDGET_SECONDS
    max_concurrent: int = DEFAULT_MAX_CONCURRENT_RETRIES
    retry_after_cap: float = DEFAULT_RETRY_AFTER_CAP_SECONDS

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay < 0 or self.max_delay < 0 or self.budget < 0:
            raise ValueError("retry delays and budget must be non-negative")
        if self.max_delay < self.base_delay:
            raise ValueError("max_delay must be >= base_delay")
        if self.max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")

    def delay_for(
        self,
        attempt: int,
        *,
        retry_after: float | None = None,
        rng: random.Random | None = None,
    ) -> float:
        """Return the backoff before ``attempt`` (1-based); 0 disables sleeping.

        Exponential base grows as ``base_delay * 2 ** (attempt - 1)`` and is
        capped by ``max_delay``. Full jitter picks uniformly from
        ``[cap/2, cap]`` so retries spread out. ``Retry-After`` wins when it is
        larger, but is capped by both ``retry_after_cap`` and ``max_delay``
        (or the whole policy cap when ``max_delay`` is smaller).
        """
        if attempt < 1:
            raise ValueError("attempt must be >= 1")
        exponential = self.base_delay * (2 ** (attempt - 1))
        cap = min(exponential, self.max_delay)
        generator = rng or random
        jittered = cap / 2 + generator.uniform(0, cap / 2) if cap > 0 else 0.0
        if retry_after is not None and retry_after > 0:
            server_delay = min(retry_after, self.retry_after_cap, self.max_delay)
            jittered = max(jittered, server_delay)
        return jittered


def is_retryable_status(status_code: int | None) -> bool:
    if status_code is None:
        return False
    return status_code == 429 or 500 <= status_code <= 599


def parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` delta-seconds header; ignore dates."""
    if value is None:
        return None
    match = _RETRY_AFTER_DELTA_PATTERN.match(value)
    if match is None:
        return None
    seconds = int(match.group(1))
    return float(seconds)


def classify_message(message: str | None) -> RetryOutcome:
    """Classify a free-form Skopeo/Helm diagnostic string.

    TLS certificate validation always wins (never retried). Any explicit
    HTTP status in the text is honoured next, so 401/403/404 stay fatal even
    when the text also contains a transient-looking phrase.
    """
    if not message:
        return RetryOutcome.FATAL
    lowered = message.casefold()
    if any(marker in lowered for marker in _TLS_MARKERS):
        return RetryOutcome.FATAL
    statuses = {int(match.group(1)) for match in _HTTP_STATUS_PATTERN.finditer(lowered)}
    if statuses:
        if any(is_retryable_status(status) for status in statuses):
            return RetryOutcome.RETRYABLE
        return RetryOutcome.FATAL
    if any(marker in lowered for marker in _TRANSIENT_MARKERS):
        return RetryOutcome.RETRYABLE
    return RetryOutcome.FATAL


def is_retryable_message(message: str | None) -> bool:
    return classify_message(message) == RetryOutcome.RETRYABLE


def next_retry_at(delay_seconds: float, *, now: datetime | None = None) -> datetime:
    reference = now or datetime.now(UTC)
    return reference + timedelta(seconds=max(delay_seconds, 0.0))


def _log_attempt(
    *,
    operation: str,
    attempt: int,
    max_attempts: int,
    error_code: str,
    delay: float,
    reason: str,
) -> None:
    safe_reason = redact_log_text(reason)[:200]
    logger.warning(
        "Registry retry %s attempt=%d/%d code=%s delay=%.2fs next_retry_at=%s reason=%s",
        operation,
        attempt,
        max_attempts,
        error_code,
        delay,
        next_retry_at(delay).isoformat(),
        safe_reason,
    )


def _log_exhausted(
    *, operation: str, attempts: int, error_code: str, reason: str
) -> None:
    safe_reason = redact_log_text(reason)[:200]
    logger.error(
        "Registry retry %s exhausted attempts=%d code=%s reason=%s",
        operation,
        attempts,
        error_code,
        safe_reason,
    )


class RetryBudget:
    """Per-sequence retry limiter: attempts, wall-clock backoff budget, semaphore."""

    def __init__(
        self,
        policy: RetryPolicy,
        *,
        semaphore: asyncio.Semaphore | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.policy = policy
        self._semaphore = semaphore
        self._rng = rng
        self.attempts = 0
        self.spent = 0.0

    async def run[T](
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        classify: Callable[[BaseException], tuple[str, str] | None],
        name: str,
    ) -> T:
        """Run ``operation`` until success, a fatal error, or exhausted budget.

        ``classify`` returns ``(error_code, reason)`` for a retryable error or
        ``None`` when the exception must propagate unchanged. When attempts or
        the budget are exhausted, the last original exception is re-raised so
        callers keep their existing error codes and messages.
        """
        policy = self.policy
        acquired = False
        if self._semaphore is not None:
            await self._semaphore.acquire()
            acquired = True
        try:
            attempt = 1
            while True:
                self.attempts = attempt
                try:
                    return await operation()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    verdict = classify(exc)
                    if verdict is None:
                        raise
                    error_code, reason = verdict
                    if attempt >= policy.max_attempts:
                        _log_exhausted(
                            operation=name,
                            attempts=attempt,
                            error_code=error_code,
                            reason=reason,
                        )
                        raise
                    retry_after = getattr(exc, "retry_after", None)
                    delay = policy.delay_for(
                        attempt,
                        retry_after=retry_after if isinstance(
                            retry_after, (int, float)
                        ) else None,
                        rng=self._rng,
                    )
                    if self.spent + delay > policy.budget:
                        _log_exhausted(
                            operation=name,
                            attempts=attempt,
                            error_code=error_code,
                            reason=f"{reason} (retry budget exhausted)",
                        )
                        raise
                    _log_attempt(
                        operation=name,
                        attempt=attempt,
                        max_attempts=policy.max_attempts,
                        error_code=error_code,
                        delay=delay,
                        reason=reason,
                    )
                    # Cancellation during the backoff aborts the sequence.
                    await asyncio.sleep(delay)
                    self.spent += delay
                    attempt += 1
        finally:
            if acquired and self._semaphore is not None:
                self._semaphore.release()


def new_semaphore(policy: RetryPolicy) -> asyncio.Semaphore:
    return asyncio.Semaphore(policy.max_concurrent)

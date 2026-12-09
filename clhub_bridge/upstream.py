"""Bounded pre-stream upstream retry with Retry-After parsing and telemetry (zero third-party deps)."""

from __future__ import annotations

from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import os
import random
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional
import urllib.error
import urllib.request

from .breaker import ErrorKind, classify_upstream_error

RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})

_HARD_QUOTA_MARKERS = (
    "insufficient balance",
    "insufficient_balance",
    "insufficient_quota",
    "credit balance is too low",
    "billing hard limit",
    "account is out of credits",
)


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, float(raw.strip()))
    except ValueError:
        return default


def parse_retry_after(headers: Any, *, now: Optional[float] = None) -> Optional[int]:
    """Parse HTTP Retry-After header (delta-seconds or HTTP-date) into positive integer seconds."""
    if headers is None:
        return None
    raw: Optional[str] = None
    if hasattr(headers, "get"):
        val = headers.get("Retry-After")
        if val is None:
            val = headers.get("retry-after")
        if isinstance(val, str):
            raw = val.strip()
        elif isinstance(val, (int, float)):
            raw = str(val)
    if not raw:
        return None

    try:
        secs = int(float(raw))
        return secs if secs > 0 else None
    except ValueError:
        pass

    try:
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return None
        ts = time.time() if now is None else now
        delta = int(dt.timestamp() - ts + 0.999)
        return delta if delta > 0 else None
    except Exception:
        return None


def _is_hard_quota_body(body: str) -> bool:
    lower = (body or "").lower()
    return any(marker in lower for marker in _HARD_QUOTA_MARKERS)


@dataclass(frozen=True)
class UpstreamRetryPolicy:
    max_retries: int = 2
    base_delay_seconds: float = 0.5
    max_wait_seconds: float = 5.0

    @classmethod
    def from_env(cls, *, is_fallback_chain: bool = False) -> "UpstreamRetryPolicy":
        if is_fallback_chain:
            max_retries = _env_int("CLHUB_UPSTREAM_FALLBACK_RETRIES", 0, minimum=0)
        else:
            max_retries = _env_int("CLHUB_UPSTREAM_MAX_RETRIES", 2, minimum=0)
        base_delay = _env_float("CLHUB_UPSTREAM_RETRY_BASE_SEC", 0.5, minimum=0.01)
        max_wait = _env_float("CLHUB_UPSTREAM_RETRY_MAX_WAIT_SEC", 5.0, minimum=0.05)
        return cls(
            max_retries=max_retries,
            base_delay_seconds=base_delay,
            max_wait_seconds=max_wait,
        )


class UpstreamOpenError(Exception):
    """Structured pre-stream failure after bounded retries are exhausted or skipped."""

    def __init__(
        self,
        *,
        status_code: int,
        message: str,
        body: str = "",
        kind: str = ErrorKind.RETRYABLE,
        retry_after: Optional[int] = None,
        should_retry: Optional[bool] = None,
        attempts: int = 1,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.body = body
        self.kind = kind
        self.retry_after = retry_after
        self.should_retry = should_retry
        self.attempts = attempts


class UpstreamRetryStats:
    """Thread-safe counter tracking pre-stream upstream retry attempts and recoveries."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests = 0
        self._retries = 0
        self._recovered = 0
        self._exhausted = 0
        self._by_provider: Dict[str, Dict[str, int]] = {}

    def _bucket(self, provider_id: str) -> Dict[str, int]:
        pid = provider_id or "unknown"
        bucket = self._by_provider.get(pid)
        if bucket is None:
            bucket = {
                "requests": 0,
                "retries": 0,
                "recovered": 0,
                "exhausted": 0,
            }
            self._by_provider[pid] = bucket
        return bucket

    def record_outcome(
        self,
        provider_id: str,
        *,
        retries_used: int,
        succeeded: bool,
    ) -> None:
        with self._lock:
            self._requests += 1
            b = self._bucket(provider_id)
            b["requests"] += 1
            if retries_used > 0:
                self._retries += retries_used
                b["retries"] += retries_used
                if succeeded:
                    self._recovered += 1
                    b["recovered"] += 1
                else:
                    self._exhausted += 1
                    b["exhausted"] += 1

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "requests": self._requests,
                "retries": self._retries,
                "recovered": self._recovered,
                "exhausted": self._exhausted,
                "by_provider": {
                    pid: dict(stats)
                    for pid, stats in sorted(self._by_provider.items())
                },
            }

    def reset(self) -> None:
        with self._lock:
            self._requests = 0
            self._retries = 0
            self._recovered = 0
            self._exhausted = 0
            self._by_provider.clear()


def _is_retryable_network_exception(exc: Exception) -> bool:
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            ConnectionResetError,
            ConnectionAbortedError,
            ConnectionRefusedError,
            BrokenPipeError,
        ),
    )


def _sleep_cancellable(
    seconds: float,
    *,
    is_cancelled: Optional[Callable[[], bool]],
    sleep_fn: Callable[[float], None],
) -> bool:
    """Sleep up to `seconds`, aborting early if `is_cancelled()` becomes True.

    Returns False if cancelled before sleep finished, True otherwise.
    """
    if seconds <= 0:
        return not (is_cancelled and is_cancelled())
    if is_cancelled is None:
        sleep_fn(seconds)
        return True
    remaining = seconds
    step = 0.2
    while remaining > 0:
        if is_cancelled():
            return False
        chunk = min(step, remaining)
        sleep_fn(chunk)
        remaining -= chunk
    return not is_cancelled()


def open_upstream_with_retry(
    open_fn: Callable[[], Any],
    *,
    provider_id: str,
    policy: Optional[UpstreamRetryPolicy] = None,
    stats: Optional[UpstreamRetryStats] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    log_fn: Optional[Callable[..., None]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    jitter_fn: Callable[[float, float], float] = random.uniform,
) -> Any:
    """Open an upstream HTTP response with bounded backoff retries before any byte is sent.

    Raises UpstreamOpenError on non-retryable or exhausted failures, or BrokenPipeError
    if the downstream client disconnects during backoff.
    """
    pol = policy or UpstreamRetryPolicy.from_env(is_fallback_chain=False)
    max_attempts = 1 + max(0, int(pol.max_retries))
    retries_used = 0

    for attempt in range(1, max_attempts + 1):
        if is_cancelled and is_cancelled():
            raise BrokenPipeError("Client disconnected before upstream attempt")
        try:
            resp = open_fn()
            if stats is not None:
                stats.record_outcome(provider_id, retries_used=retries_used, succeeded=True)
            return resp
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="ignore")
            except Exception:
                err_body = ""
            status = int(getattr(e, "code", 502) or 502)
            retry_after = parse_retry_after(getattr(e, "headers", None))
            kind = classify_upstream_error(status, err_body)
            message = f"Upstream error ({status}): {err_body}"

            can_retry = (
                attempt < max_attempts
                and status in RETRYABLE_HTTP_STATUSES
                and not _is_hard_quota_body(err_body)
                and (retry_after is None or retry_after <= pol.max_wait_seconds)
            )
            if not can_retry:
                if stats is not None:
                    stats.record_outcome(provider_id, retries_used=retries_used, succeeded=False)
                should_retry = False if (
                    kind in (ErrorKind.NON_RETRYABLE, ErrorKind.AUTH_ERROR)
                    or _is_hard_quota_body(err_body)
                    or (retry_after is not None and retry_after > pol.max_wait_seconds)
                ) else None
                raise UpstreamOpenError(
                    status_code=status,
                    message=message,
                    body=err_body,
                    kind=kind,
                    retry_after=retry_after,
                    should_retry=should_retry,
                    attempts=attempt,
                ) from e

            exp_delay = min(pol.max_wait_seconds, pol.base_delay_seconds * (2 ** (attempt - 1)))
            if retry_after is not None:
                wait_sec = min(pol.max_wait_seconds, float(retry_after))
            else:
                jitter = jitter_fn(0.8, 1.2)
                wait_sec = min(pol.max_wait_seconds, max(0.01, exp_delay * jitter))

            retries_used += 1
            if log_fn:
                log_fn(
                    "Upstream retry: provider=%s status=%d attempt=%d/%d wait=%.2fs retry_after=%s",
                    provider_id, status, attempt, max_attempts, wait_sec, retry_after,
                )
            if not _sleep_cancellable(wait_sec, is_cancelled=is_cancelled, sleep_fn=sleep_fn):
                raise BrokenPipeError("Client disconnected during upstream retry backoff") from e
        except Exception as e:
            is_timeout = isinstance(e, (TimeoutError, socket.timeout)) or (
                isinstance(e, urllib.error.URLError) and isinstance(getattr(e, "reason", None), (TimeoutError, socket.timeout))
            )
            status = 504 if is_timeout else 502
            message = f"Upstream connection failed: {e}"
            can_retry = attempt < max_attempts and _is_retryable_network_exception(e)
            if not can_retry:
                if stats is not None:
                    stats.record_outcome(provider_id, retries_used=retries_used, succeeded=False)
                raise UpstreamOpenError(
                    status_code=status,
                    message=message,
                    body=str(e),
                    kind=ErrorKind.RETRYABLE,
                    retry_after=None,
                    should_retry=None,
                    attempts=attempt,
                ) from e

            exp_delay = min(pol.max_wait_seconds, pol.base_delay_seconds * (2 ** (attempt - 1)))
            jitter = jitter_fn(0.8, 1.2)
            wait_sec = min(pol.max_wait_seconds, max(0.01, exp_delay * jitter))
            retries_used += 1
            if log_fn:
                log_fn(
                    "Upstream retry: provider=%s error=%s attempt=%d/%d wait=%.2fs",
                    provider_id, type(e).__name__, attempt, max_attempts, wait_sec,
                )
            if not _sleep_cancellable(wait_sec, is_cancelled=is_cancelled, sleep_fn=sleep_fn):
                raise BrokenPipeError("Client disconnected during upstream retry backoff") from e

    raise UpstreamOpenError(
        status_code=502,
        message=f"Upstream request failed for provider '{provider_id}'",
        kind=ErrorKind.RETRYABLE,
        attempts=max_attempts,
    )

"""Unit tests for bounded pre-stream upstream retry and Retry-After parsing."""

from __future__ import annotations

import io
import os
import unittest
from unittest import mock
import urllib.error

from clhub_bridge.breaker import ErrorKind
from clhub_bridge.upstream import (
    UpstreamOpenError,
    UpstreamRetryPolicy,
    UpstreamRetryStats,
    open_upstream_with_retry,
    parse_retry_after,
)


def _http_error(code: int, body: str = "", headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://localhost/v1/messages",
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},
        fp=io.BytesIO(body.encode("utf-8")),
    )


class TestRetryAfterParsing(unittest.TestCase):
    def test_parses_integer_seconds_and_http_date(self) -> None:
        self.assertEqual(parse_retry_after({"Retry-After": "3"}), 3)
        self.assertEqual(parse_retry_after({"retry-after": " 12 "}), 12)
        self.assertIsNone(parse_retry_after({"Retry-After": "0"}))
        self.assertIsNone(parse_retry_after({"Retry-After": "not-a-date"}))
        # RFC 7231 HTTP-date 45 seconds in the future
        now = 1_700_000_000.0
        # 1700000045 -> Tue, 14 Nov 2023 22:14:05 GMT
        self.assertEqual(
            parse_retry_after({"Retry-After": "Tue, 14 Nov 2023 22:14:05 GMT"}, now=now),
            45,
        )
        # Past date returns None
        self.assertIsNone(
            parse_retry_after({"Retry-After": "Tue, 14 Nov 2023 22:10:00 GMT"}, now=now)
        )


class TestUpstreamRetry(unittest.TestCase):
    def test_retries_transient_503_and_recovers(self) -> None:
        calls = {"n": 0}
        sleeps: list[float] = []
        stats = UpstreamRetryStats()

        def open_fn():
            calls["n"] += 1
            if calls["n"] < 3:
                raise _http_error(503, "service unavailable")
            return {"ok": True}

        resp = open_upstream_with_retry(
            open_fn,
            provider_id="qwen",
            policy=UpstreamRetryPolicy(max_retries=2, base_delay_seconds=0.5, max_wait_seconds=5.0),
            stats=stats,
            sleep_fn=sleeps.append,
            jitter_fn=lambda a, b: 1.0,
        )
        self.assertEqual(resp, {"ok": True})
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [0.5, 1.0])
        snap = stats.snapshot()
        self.assertEqual(snap["requests"], 1)
        self.assertEqual(snap["retries"], 2)
        self.assertEqual(snap["recovered"], 1)
        self.assertEqual(snap["exhausted"], 0)
        self.assertEqual(snap["by_provider"]["qwen"]["recovered"], 1)

    def test_short_429_respects_retry_after_and_recovers(self) -> None:
        calls = {"n": 0}
        sleeps: list[float] = []

        def open_fn():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _http_error(429, "rate limited", headers={"Retry-After": "2"})
            return "recovered"

        resp = open_upstream_with_retry(
            open_fn,
            provider_id="deepseek",
            policy=UpstreamRetryPolicy(max_retries=2, base_delay_seconds=0.5, max_wait_seconds=5.0),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(resp, "recovered")
        self.assertEqual(sleeps, [2.0])

    def test_long_retry_after_fails_fast_and_preserves_header(self) -> None:
        calls = {"n": 0}
        sleeps: list[float] = []

        def open_fn():
            calls["n"] += 1
            raise _http_error(429, "rate limit exceeded", headers={"Retry-After": "120"})

        with self.assertRaises(UpstreamOpenError) as ctx:
            open_upstream_with_retry(
                open_fn,
                provider_id="gemini",
                policy=UpstreamRetryPolicy(max_retries=2, base_delay_seconds=0.5, max_wait_seconds=5.0),
                sleep_fn=sleeps.append,
            )
        self.assertEqual(calls["n"], 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.retry_after, 120)
        self.assertEqual(ctx.exception.kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertFalse(ctx.exception.should_retry)

    def test_hard_quota_body_and_4xx_never_retry(self) -> None:
        for code, body, expected_kind in (
            (429, "insufficient_quota: billing hard limit reached", ErrorKind.QUOTA_EXHAUSTED),
            (402, "insufficient balance", ErrorKind.QUOTA_EXHAUSTED),
            (401, "invalid api key", ErrorKind.AUTH_ERROR),
            (400, "invalid request payload", ErrorKind.NON_RETRYABLE),
        ):
            calls = {"n": 0}

            def open_fn():
                calls["n"] += 1
                raise _http_error(code, body)

            with self.assertRaises(UpstreamOpenError) as ctx:
                open_upstream_with_retry(
                    open_fn,
                    provider_id="grok",
                    policy=UpstreamRetryPolicy(max_retries=2),
                    sleep_fn=lambda _: None,
                )
            self.assertEqual(calls["n"], 1, f"HTTP {code} ({body}) must not retry")
            self.assertEqual(ctx.exception.kind, expected_kind)
            self.assertFalse(ctx.exception.should_retry)

    def test_network_timeout_retries_and_reports_504_when_exhausted(self) -> None:
        calls = {"n": 0}
        stats = UpstreamRetryStats()

        def open_fn():
            calls["n"] += 1
            raise TimeoutError("timed out")

        with self.assertRaises(UpstreamOpenError) as ctx:
            open_upstream_with_retry(
                open_fn,
                provider_id="qwen",
                policy=UpstreamRetryPolicy(max_retries=2, base_delay_seconds=0.1, max_wait_seconds=1.0),
                stats=stats,
                sleep_fn=lambda _: None,
                jitter_fn=lambda a, b: 1.0,
            )
        self.assertEqual(calls["n"], 3)
        self.assertEqual(ctx.exception.status_code, 504)
        self.assertEqual(ctx.exception.kind, ErrorKind.RETRYABLE)
        self.assertEqual(ctx.exception.attempts, 3)
        snap = stats.snapshot()
        self.assertEqual(snap["retries"], 2)
        self.assertEqual(snap["exhausted"], 1)

    def test_client_disconnect_aborts_retry_backoff(self) -> None:
        disconnected = {"flag": False}

        def open_fn():
            disconnected["flag"] = True
            raise _http_error(502, "bad gateway")

        with self.assertRaises(BrokenPipeError):
            open_upstream_with_retry(
                open_fn,
                provider_id="qwen",
                policy=UpstreamRetryPolicy(max_retries=2, base_delay_seconds=1.0, max_wait_seconds=5.0),
                is_cancelled=lambda: disconnected["flag"],
                sleep_fn=lambda _: None,
            )

    def test_fallback_chain_policy_defaults_to_zero_local_retries(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLHUB_UPSTREAM_FALLBACK_RETRIES", None)
            os.environ.pop("CLHUB_UPSTREAM_MAX_RETRIES", None)
            pol_main = UpstreamRetryPolicy.from_env(is_fallback_chain=False)
            pol_fb = UpstreamRetryPolicy.from_env(is_fallback_chain=True)
            self.assertEqual(pol_main.max_retries, 2)
            self.assertEqual(pol_fb.max_retries, 0)


if __name__ == "__main__":
    unittest.main()

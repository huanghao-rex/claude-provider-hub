"""Regression tests for CircuitBreaker TLA+ invariants (B1, B2, B3)."""

from __future__ import annotations

import os
import tempfile
import unittest

from clhub_bridge.breaker import CircuitBreaker, ErrorKind


class TestCircuitBreakerTLAInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self._td.name, "breaker.json")
        self.breaker = CircuitBreaker(state_path=self.state_path, failure_threshold=3, probe_lease_seconds=30)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_b1_single_half_open_probe_prevents_thundering_herd(self) -> None:
        t0 = 1_000_000.0
        tripped, cooldown = self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        self.assertTrue(tripped)
        self.assertEqual(cooldown, 300)

        # Cooldown expires at t0 + 301: first worker claims the single half-open probe
        ok1, rem1, reason1 = self.breaker.try_acquire_probe("gemini", now=t0 + 301)
        self.assertTrue(ok1)
        self.assertEqual(rem1, 0)
        self.assertEqual(reason1, "half-open")

        # Second concurrent worker MUST be blocked while probe lease is active
        ok2, rem2, reason2 = self.breaker.try_acquire_probe("gemini", now=t0 + 302)
        self.assertFalse(ok2)
        self.assertGreater(rem2, 0)
        self.assertEqual(reason2, "half-open-probe-in-flight")

        # After 30s lease expires without response, a new probe can be acquired (liveness recovery)
        ok3, rem3, reason3 = self.breaker.try_acquire_probe("gemini", now=t0 + 332)
        self.assertTrue(ok3)
        self.assertEqual(reason3, "half-open")

    def test_b2_failed_half_open_retryable_probe_immediately_reopens(self) -> None:
        t0 = 2_000_000.0
        # 1st failure is QUOTA_EXHAUSTED (consecutive=1 < failure_threshold=3)
        tripped1, _ = self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        self.assertTrue(tripped1)

        # Cooldown elapses -> enter half-open
        ok, _, reason = self.breaker.try_acquire_probe("gemini", now=t0 + 301)
        self.assertTrue(ok)
        self.assertEqual(reason, "half-open")

        # Half-open probe fails with RETRYABLE (consecutive becomes 2 < 3)
        # MUST immediately re-open instead of staying half-open!
        tripped2, cooldown2 = self.breaker.record_failure("gemini", ErrorKind.RETRYABLE, now=t0 + 302)
        self.assertTrue(tripped2)
        self.assertEqual(cooldown2, 600)

        allowed_after, rem_after, _ = self.breaker.evaluate("gemini", now=t0 + 310)
        self.assertFalse(allowed_after)
        self.assertGreater(rem_after, 500)

    def test_half_open_success_closes_and_clears_probe_lease(self) -> None:
        t0 = 3_000_000.0
        self.breaker.record_failure("deepseek", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        self.assertTrue(self.breaker.try_acquire_probe("deepseek", now=t0 + 301)[0])
        self.breaker.record_success("deepseek")
        allowed, rem, reason = self.breaker.evaluate("deepseek", now=t0 + 302)
        self.assertTrue(allowed)
        self.assertEqual(rem, 0)
        self.assertEqual(reason, "")

    def test_non_retryable_never_poisons_breaker(self) -> None:
        t0 = 4_000_000.0
        for i in range(5):
            tripped, cooldown = self.breaker.record_failure("gemini", ErrorKind.NON_RETRYABLE, now=t0 + i)
            self.assertFalse(tripped)
            self.assertEqual(cooldown, 0)
        self.assertTrue(self.breaker.evaluate("gemini", now=t0 + 10)[0])


if __name__ == "__main__":
    unittest.main()

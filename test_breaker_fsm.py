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

    def test_snapshot_reports_all_fsm_states_and_reset_clears(self) -> None:
        t0 = 5_000_000.0
        self.breaker.record_failure("qwen", ErrorKind.RETRYABLE, reason="502", now=t0)
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, reason="429", now=t0)
        self.breaker.record_failure("deepseek", ErrorKind.QUOTA_EXHAUSTED, retry_after=10, reason="429", now=t0)

        snap_open = self.breaker.snapshot(now=t0 + 15)
        self.assertEqual(snap_open["providers"]["qwen"]["state"], "CLOSED")
        self.assertEqual(snap_open["providers"]["gemini"]["state"], "OPEN")
        self.assertEqual(snap_open["providers"]["deepseek"]["state"], "HALF_OPEN_READY")
        self.assertEqual(snap_open["open_providers"], ["gemini"])
        self.assertEqual(snap_open["half_open_providers"], ["deepseek"])

        ok, _, _ = self.breaker.try_acquire_probe("deepseek", now=t0 + 15)
        self.assertTrue(ok)
        snap_probing = self.breaker.snapshot(now=t0 + 16)
        self.assertEqual(snap_probing["providers"]["deepseek"]["state"], "HALF_OPEN_PROBING")
        self.assertGreater(snap_probing["providers"]["deepseek"]["probe_remaining_seconds"], 0)

        cleared_one = self.breaker.reset("gemini")
        self.assertEqual(cleared_one, ["gemini"])
        self.assertNotIn("gemini", self.breaker.snapshot(now=t0 + 16)["providers"])

        cleared_all = self.breaker.reset(None)
        self.assertEqual(cleared_all, ["deepseek", "qwen"])
        self.assertEqual(self.breaker.snapshot(now=t0 + 16)["providers"], {})

    def test_bridge_ops_cli_breaker_status_and_reset(self) -> None:
        import io
        import json
        from unittest import mock
        from clhub_bridge import ops

        t0 = 6_000_000.0
        self.breaker.record_failure(
            "gemini",
            ErrorKind.QUOTA_EXHAUSTED,
            retry_after=600,
            reason='Upstream error (503): [{\n  "error": {\n    "code": 503\n  }\n}]',
            now=t0,
        )

        with mock.patch.dict(os.environ, {"CLHUB_BREAKER_STATE_FILE": self.state_path}):
            table = ops.format_breaker_snapshot(self.breaker.snapshot(now=t0 + 1))
            gemini_lines = [ln for ln in table.splitlines() if ln.startswith("gemini")]
            self.assertEqual(len(gemini_lines), 1)
            self.assertNotIn("\n", gemini_lines[0])
            self.assertIn("Upstream error (503):", gemini_lines[0])

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = ops.main(["breaker", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertIn("gemini", data["providers"])

            buf_reset = io.StringIO()
            with mock.patch("sys.stdout", buf_reset):
                rc_reset = ops.main(["breaker", "reset", "gemini", "--json"])
            self.assertEqual(rc_reset, 0)
            reset_data = json.loads(buf_reset.getvalue())
            self.assertEqual(reset_data["cleared"], ["gemini"])
            self.assertEqual(reset_data["breakers"]["providers"], {})


if __name__ == "__main__":
    unittest.main()

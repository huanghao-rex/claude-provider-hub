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

    def test_bug_1a_stale_probe_success_cannot_close_active_probe_or_break_b2(self) -> None:
        t0 = 1_000_000.0
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        ok1, _, reason1, tok1 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 301)
        self.assertTrue(ok1)
        self.assertEqual(reason1, "half-open")
        self.assertIsNotNone(tok1)

        # Lease expires (30s) -> worker 2 acquires a new half-open probe
        ok2, _, reason2, tok2 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 332)
        self.assertTrue(ok2)
        self.assertEqual(reason2, "half-open")
        self.assertIsNotNone(tok2)
        self.assertNotEqual(tok1, tok2)

        # Stale worker 1 calls record_success() -> must NOT clear worker 2's active lease
        self.breaker.record_success("gemini", probe_token=tok1)
        ok3, rem3, reason3, tok3 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 333)
        self.assertFalse(ok3)
        self.assertGreater(rem3, 0)
        self.assertEqual(reason3, "half-open-probe-in-flight")
        self.assertIsNone(tok3)

        # Worker 2 fails with RETRYABLE -> B2 must still immediately re-open the breaker
        tripped, cooldown = self.breaker.record_failure("gemini", ErrorKind.RETRYABLE, now=t0 + 334, probe_token=tok2)
        self.assertTrue(tripped)
        self.assertEqual(cooldown, 600)

    def test_bug_1b_stale_probe_failure_cannot_double_escalate_backoff(self) -> None:
        t0 = 1_000_000.0
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        ok1, _, _, tok1 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 301)
        ok2, _, _, tok2 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 332)
        self.assertTrue(ok1 and ok2)
        self.assertNotEqual(tok1, tok2)

        # Active worker 2 fails with RETRYABLE -> re-opens with 600s backoff (step 2)
        tripped1, cd1 = self.breaker.record_failure("gemini", ErrorKind.RETRYABLE, now=t0 + 333, probe_token=tok2)
        self.assertTrue(tripped1)
        self.assertEqual(cd1, 600)

        # Stale worker 1 later fails with RETRYABLE -> must be ignored (no 600s -> 1200s escalation)
        tripped2, cd2 = self.breaker.record_failure("gemini", ErrorKind.RETRYABLE, now=t0 + 334, probe_token=tok1)
        self.assertFalse(tripped2)
        self.assertEqual(cd2, 0)
        snap = self.breaker.snapshot(now=t0 + 334)["providers"]["gemini"]
        self.assertEqual(snap["backoff_step"], 2)
        self.assertEqual(snap["remaining_seconds"], 599)

    def test_bug_1c_stale_probe_success_cannot_erase_reopened_breaker(self) -> None:
        t0 = 1_000_000.0
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        ok1, _, _, tok1 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 301)
        ok2, _, _, tok2 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 332)
        self.assertTrue(ok1 and ok2)

        # Active worker 2 fails and re-opens breaker for 600s
        tripped, cd = self.breaker.record_failure("gemini", ErrorKind.RETRYABLE, now=t0 + 333, probe_token=tok2)
        self.assertTrue(tripped)
        self.assertEqual(cd, 600)

        # Stale worker 1 reports success -> must NOT erase the re-opened breaker
        self.breaker.record_success("gemini", probe_token=tok1)
        allowed, rem, _ = self.breaker.evaluate("gemini", now=t0 + 334)
        self.assertFalse(allowed)
        self.assertGreater(rem, 500)

    def test_bug_2b_reset_invalidates_in_flight_probe_completions(self) -> None:
        t0 = 1_000_000.0

        # Sub-case 1: late record_success() from pre-reset probe cannot clear post-reset OPEN breaker
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        ok1, _, _, tok1 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 301)
        self.assertTrue(ok1)
        self.breaker.reset("gemini")
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0 + 302)
        self.breaker.record_success("gemini", probe_token=tok1)
        allowed, rem, _ = self.breaker.evaluate("gemini", now=t0 + 303)
        self.assertFalse(allowed)
        self.assertGreater(rem, 200)

        # Sub-case 2: late RETRYABLE from pre-reset probe is ignored
        self.breaker.reset("gemini")
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        ok2, _, _, tok2 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 301)
        self.assertTrue(ok2)
        self.breaker.reset("gemini")
        tripped_r, cd_r = self.breaker.record_failure("gemini", ErrorKind.RETRYABLE, now=t0 + 302, probe_token=tok2)
        self.assertFalse(tripped_r)
        self.assertEqual(cd_r, 0)
        self.assertNotIn("gemini", self.breaker.snapshot(now=t0 + 302)["providers"])

        # Sub-case 3: late QUOTA_EXHAUSTED from pre-reset probe is ignored
        self.breaker.reset("gemini")
        self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        ok3, _, _, tok3 = self.breaker.try_acquire_probe_with_token("gemini", now=t0 + 301)
        self.assertTrue(ok3)
        self.breaker.reset("gemini")
        tripped_q, cd_q = self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0 + 302, probe_token=tok3)
        self.assertFalse(tripped_q)
        self.assertEqual(cd_q, 0)
        self.assertNotIn("gemini", self.breaker.snapshot(now=t0 + 302)["providers"])

    def test_bugs_2a_2c_retry_after_zero_and_subsecond_policy(self) -> None:
        t0 = 1_000_000.0
        # Bug 2A: retry_after=0 is treated as absent and falls back to backoff schedule (300s)
        tripped_0, cd_0 = self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, retry_after=0, now=t0)
        self.assertTrue(tripped_0)
        self.assertEqual(cd_0, 300)
        snap_0 = self.breaker.snapshot(now=t0)["providers"]["gemini"]
        self.assertEqual(snap_0["state"], "OPEN")
        self.assertEqual(snap_0["backoff_step"], 1)
        self.assertEqual(snap_0["remaining_seconds"], 300)

        # Bug 2C: sub-second retry_after (0 < retry_after < 1) rounds up via math.ceil -> 1s
        self.breaker.reset("gemini")
        tripped_sub, cd_sub = self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, retry_after=0.5, now=t0)
        self.assertTrue(tripped_sub)
        self.assertEqual(cd_sub, 1)
        snap_sub = self.breaker.snapshot(now=t0)["providers"]["gemini"]
        self.assertEqual(snap_sub["state"], "OPEN")
        self.assertEqual(snap_sub["remaining_seconds"], 1)
        allowed_sub, rem_sub, _ = self.breaker.evaluate("gemini", now=t0 + 0.5)
        self.assertFalse(allowed_sub)
        self.assertEqual(rem_sub, 1)


if __name__ == "__main__":
    unittest.main()

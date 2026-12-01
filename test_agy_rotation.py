#!/usr/bin/env python3
"""Unit and CLI tests for unified AGY usage snapshot and auto-rotation engine (P1)."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from clhub_bridge import agy_accounts, agy_rotation


def _snap(accounts_spec, *, preferred="default", now=1000000):
    """Build synthetic usage-snapshot.json dict for pure evaluator tests."""
    accs = {}
    for aid, cfg in accounts_spec.items():
        buckets = {}
        if "gem5h" in cfg:
            buckets["gemini-5h"] = {"remaining_fraction": cfg["gem5h"] / 100.0, "disabled": False}
        if "gemWk" in cfg:
            buckets["gemini-weekly"] = {"remaining_fraction": cfg["gemWk"] / 100.0, "disabled": False}
        if "p5h" in cfg:
            buckets["3p-5h"] = {"remaining_fraction": cfg["p5h"] / 100.0, "disabled": False}
        accs[aid] = {
            "id": aid,
            "preferred": aid == preferred,
            "disabled": bool(cfg.get("disabled", False)),
            "status": cfg.get("status", "ok"),
            "fetched_at": now,
            "ttl_secs": 300,
            "buckets": buckets,
            "cooldowns": cfg.get("cooldowns", {}),
        }
    return {"schema_version": 1, "written_at": now, "preferred": preferred, "accounts": accs}


class AgyRotationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.host_home = os.path.join(self.root, "host_home")
        self.acc_dir = os.path.join(self.root, "accounts")
        self.state_dir = os.path.join(self.host_home, ".claude-agy")
        os.makedirs(os.path.join(self.host_home, ".gemini", "antigravity-cli"), exist_ok=True)
        os.makedirs(self.state_dir, exist_ok=True)
        with open(os.path.join(self.host_home, ".gemini", "antigravity-cli", "jetski_state.pbtxt"), "w", encoding="utf-8") as f:
            f.write("state: ok\n")

        self._orig_env = os.environ.copy()
        os.environ["CLHUB_AGY_REAL_HOME"] = self.host_home
        os.environ["CLHUB_AGY_ACCOUNTS_DIR"] = self.acc_dir
        os.environ["CLHUB_AGY_STATE_FILE"] = os.path.join(self.state_dir, "quota.json")
        os.environ["CLHUB_AGY_PREFERRED_FILE"] = os.path.join(self.state_dir, "preferred_account")
        os.environ["CLHUB_AGY_META_FILE"] = os.path.join(self.state_dir, "agy_accounts_meta.json")
        os.environ["CLHUB_AGY_USAGE_CACHE"] = os.path.join(self.state_dir, "agy_usage_cache.json")
        os.environ["CLHUB_AGY_SNAPSHOT_FILE"] = os.path.join(self.state_dir, "usage-snapshot.json")
        os.environ["CLHUB_AGY_ROTATION_RULES_FILE"] = os.path.join(self.state_dir, "rotation-rules.json")
        os.environ["CLHUB_AGY_ROTATION_AUDIT_FILE"] = os.path.join(self.state_dir, "rotation-audit.json")
        os.environ["CLHUB_AGY_ROTATION_BREAKER_FILE"] = os.path.join(self.state_dir, "rotation-breaker.json")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_env)
        self.tmp.cleanup()

    def _add_isolated(self, name):
        cli_dir = os.path.join(self.acc_dir, name, ".gemini", "antigravity-cli")
        os.makedirs(cli_dir, exist_ok=True)
        with open(os.path.join(cli_dir, "jetski_state.pbtxt"), "w", encoding="utf-8") as f:
            f.write("state: ok\n")

    def test_validate_rules_schema(self):
        good = agy_rotation.default_rules_doc(mode="confirm", threshold=15)
        self.assertEqual(agy_rotation.validate_rules_doc(good), [])

        bad = {
            "schema_version": 1,
            "rules": [
                {"id": "r1", "group": "invalid", "window": "bad", "mode": "yolo", "trigger_remaining_lte": 150},
                {"id": "r1", "group": "gemini", "selector": "explicit", "trigger_remaining_lte": 10},
            ],
        }
        errs = agy_rotation.validate_rules_doc(bad)
        self.assertTrue(any("invalid group" in e for e in errs))
        self.assertTrue(any("duplicate rule id" in e for e in errs))
        self.assertTrue(any("explicit selector" in e for e in errs))

    def test_pure_evaluator_triggers_guards_breaker_and_selector(self):
        now = 1_700_000_000
        rules = agy_rotation.default_rules_doc(mode="confirm", threshold=15)

        # 1. Active healthy -> ok, no recommendation
        s_ok = _snap({"default": {"gem5h": 60, "gemWk": 70}, "account2": {"gem5h": 90, "gemWk": 95}}, now=now)
        ev = agy_rotation.evaluate_rotation(rules, s_ok, "default", now=now)
        self.assertIsNone(ev["recommendation"])
        self.assertEqual(ev["decisions"][0]["status"], "ok")

        # 2. Active <= 15%, picks fullest healthy candidate (account3 > account2)
        s_low = _snap(
            {
                "default": {"gem5h": 12, "gemWk": 50},
                "account2": {"gem5h": 65, "gemWk": 80},
                "account3": {"gem5h": 92, "gemWk": 95},
            },
            now=now,
        )
        ev2 = agy_rotation.evaluate_rotation(rules, s_low, "default", now=now)
        self.assertEqual(ev2["recommendation"]["to_account"], "account3")
        self.assertEqual(ev2["recommendation"]["from_remaining_pct"], 12)
        self.assertEqual(ev2["recommendation"]["to_remaining_pct"], 92)

        # 3. Hysteresis min_margin_pct prevents ping-pong when candidate isn't +10% better
        s_close = _snap(
            {"default": {"gem5h": 15, "gemWk": 50}, "account2": {"gem5h": 22, "gemWk": 50}},
            now=now,
        )
        ev_close = agy_rotation.evaluate_rotation(rules, s_close, "default", now=now)
        self.assertIsNone(ev_close["recommendation"])
        self.assertEqual(ev_close["decisions"][0]["status"], "no_candidate")

        # 4. Cooldown guard blocks rapid re-swap within 300s
        recent_audit = {
            "entries": [
                {"timestamp": now - 60, "rule_id": "gemini-low-watermark", "outcome": "swapped"}
            ]
        }
        ev_cd = agy_rotation.evaluate_rotation(rules, s_low, "default", audit_doc=recent_audit, now=now)
        self.assertIsNone(ev_cd["recommendation"])
        self.assertEqual(ev_cd["decisions"][0]["status"], "skipped_guard")

        # 5. Hourly cap guard blocks > 6 swaps in 1 hour
        hourly_audit = {
            "entries": [
                {"timestamp": now - 400 - i * 100, "rule_id": "other", "outcome": "swapped"}
                for i in range(6)
            ]
        }
        ev_cap = agy_rotation.evaluate_rotation(rules, s_low, "default", audit_doc=hourly_audit, now=now)
        self.assertIsNone(ev_cap["recommendation"])
        self.assertEqual(ev_cap["decisions"][0]["status"], "skipped_guard")

        # 6. Breaker open skips rule
        breaker_open = {"rules": {"gemini-low-watermark": {"opened_until": now + 600}}}
        ev_brk = agy_rotation.evaluate_rotation(rules, s_low, "default", breaker_doc=breaker_open, now=now)
        self.assertIsNone(ev_brk["recommendation"])
        self.assertEqual(ev_brk["decisions"][0]["status"], "breaker_open")

        # 7. Disabled candidate is skipped
        s_dis = _snap(
            {
                "default": {"gem5h": 10, "gemWk": 50},
                "account2": {"gem5h": 80, "gemWk": 90, "disabled": True},
                "account3": {"gem5h": 55, "gemWk": 60},
            },
            now=now,
        )
        ev_dis = agy_rotation.evaluate_rotation(rules, s_dis, "default", now=now)
        self.assertEqual(ev_dis["recommendation"]["to_account"], "account3")

    def test_orchestrator_confirm_vs_apply_vs_auto_and_breaker(self):
        self._add_isolated("account2")
        with open(os.environ["CLHUB_AGY_PREFERRED_FILE"], "w", encoding="utf-8") as f:
            f.write("default\n")

        now = time.time()
        agy_rotation.save_rules(agy_rotation.default_rules_doc(mode="confirm", threshold=15))
        snap = _snap(
            {"default": {"gem5h": 10, "gemWk": 50}, "account2": {"gem5h": 85, "gemWk": 90}},
            preferred="default",
            now=int(now),
        )
        agy_rotation._atomic_write_json(agy_rotation.snapshot_path(), snap, mode=0o600)

        # Verify 0600 file permissions on snapshot
        st_mode = stat.S_IMODE(os.stat(agy_rotation.snapshot_path()).st_mode)
        self.assertEqual(st_mode, 0o600)

        # Confirm mode: does NOT swap preferred_account yet, writes pending_confirm audit
        res_c = agy_rotation.run_rotation_cycle(refresh=False, force_apply=False, now=now)
        self.assertEqual(res_c["action_taken"], "pending_confirm")
        self.assertEqual(agy_accounts.read_preferred_account(), "default")

        # Explicit apply: swaps preferred_account to account2 and records swapped audit
        res_a = agy_rotation.run_rotation_cycle(refresh=False, force_apply=True, now=now + 1)
        self.assertEqual(res_a["action_taken"], "swapped")
        self.assertEqual(agy_accounts.read_preferred_account(), "account2")
        self.assertEqual(agy_rotation.load_snapshot()["preferred"], "account2")

        # Auto mode: swaps automatically when account2 drops low after cooldown
        agy_rotation.set_rule_mode("auto")
        snap2 = _snap(
            {"default": {"gem5h": 88, "gemWk": 90}, "account2": {"gem5h": 8, "gemWk": 40}},
            preferred="account2",
            now=int(now + 400),
        )
        agy_rotation._atomic_write_json(agy_rotation.snapshot_path(), snap2, mode=0o600)
        res_auto = agy_rotation.run_rotation_cycle(refresh=False, force_apply=False, now=now + 400)
        self.assertEqual(res_auto["action_taken"], "swapped")
        self.assertEqual(agy_accounts.read_preferred_account(), "default")

        # Breaker trips open after 3 consecutive failures and resets cleanly
        for i in range(3):
            b = agy_rotation.record_breaker_failure("gemini-low-watermark", f"err-{i}", now=now + 500)
        self.assertGreater(b["opened_until"], now + 500)
        agy_rotation.reset_breaker("gemini-low-watermark")
        self.assertEqual(agy_rotation.load_breaker()["rules"], {})

    def test_statusline_and_clhub_cli_p1_roundtrip(self):
        self._add_isolated("account2")
        env = os.environ.copy()
        env["HOME"] = self.host_home

        # Init rules via CLI
        r_init = subprocess.run(
            [os.path.join(REPO_DIR, "clhub"), "agy-rotate", "init", "--mode", "confirm", "--threshold", "20", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(json.loads(r_init.stdout)["created"])

        # Write unified snapshot showing default low (15%) and account2 high (88%)
        snap = _snap(
            {"default": {"gem5h": 15, "gemWk": 40}, "account2": {"gem5h": 88, "gemWk": 95}},
            preferred="default",
            now=int(time.time()),
        )
        agy_rotation._atomic_write_json(agy_rotation.snapshot_path(), snap, mode=0o600)

        # Statusline should read unified snapshot and display swap hint
        env_sl = env.copy()
        env_sl["CLHUB_AGY_ACTIVE_ACCOUNT"] = "default"
        sl = subprocess.run(
            ["bash", os.path.join(REPO_DIR, "agy-account-statusline.sh")],
            input=json.dumps({"cwd": "/tmp/demo", "model": {"id": "gemini-4-neon-high"}}),
            env=env_sl,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("5h 15%", sl.stdout)
        self.assertIn("建议切→account2", sl.stdout)

        # CLI status + apply + audit
        r_apply = subprocess.run(
            [os.path.join(REPO_DIR, "clhub"), "agy-rotate", "apply", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(r_apply.stdout)["action_taken"], "swapped")
        r_audit = subprocess.run(
            [os.path.join(REPO_DIR, "clhub"), "agy-rotate", "audit", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        entries = json.loads(r_audit.stdout)["entries"]
        self.assertEqual(entries[-1]["outcome"], "swapped")
        self.assertEqual(entries[-1]["to_account"], "account2")


if __name__ == "__main__":
    unittest.main()

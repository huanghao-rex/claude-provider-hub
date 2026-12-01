#!/usr/bin/env python3
"""Unit and CLI tests for native AGY multi-account management (P0)."""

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

import bridge
from clhub_bridge import agy_accounts


class AgyAccountsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.host_home = os.path.join(self.root, "host_home")
        self.acc_dir = os.path.join(self.root, "accounts")
        self.state_dir = os.path.join(self.host_home, ".claude-agy")
        os.makedirs(os.path.join(self.host_home, ".gemini", "antigravity-cli"), exist_ok=True)
        os.makedirs(os.path.join(self.host_home, ".gemini", "config", "plugins"), exist_ok=True)
        os.makedirs(os.path.join(self.host_home, ".gemini", "config", "skills"), exist_ok=True)
        os.makedirs(os.path.join(self.host_home, ".gemini", "skills"), exist_ok=True)
        os.makedirs(os.path.join(self.host_home, ".agents"), exist_ok=True)
        os.makedirs(os.path.join(self.host_home, ".ssh"), exist_ok=True)
        os.makedirs(os.path.join(self.host_home, ".config", "gh"), exist_ok=True)
        os.makedirs(os.path.join(self.host_home, ".local", "bin"), exist_ok=True)
        os.makedirs(self.state_dir, exist_ok=True)

        with open(os.path.join(self.host_home, ".gemini", "GEMINI.md"), "w", encoding="utf-8") as f:
            f.write("# Global rules\n")
        with open(os.path.join(self.host_home, ".gemini", "config", "mcp_config.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"vmark": {}}}, f)
        with open(os.path.join(self.host_home, ".gitconfig"), "w", encoding="utf-8") as f:
            f.write("[user]\n\tname = Test\n")
        with open(os.path.join(self.host_home, ".gemini", "antigravity-cli", "settings.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "colorScheme": "dark",
                    "model": "Gemini 4 Neon (High)",
                    "trustedWorkspaces": ["/tmp/ws1"],
                    "permissions": {"allow": ["command(git status)", "command(ls)"]},
                },
                f,
            )
        with open(os.path.join(self.host_home, ".gemini", "antigravity-cli", "jetski_state.pbtxt"), "w", encoding="utf-8") as f:
            f.write("state: ok\n")

        # Fake agy binary for clean/run tests
        self.fake_agy = os.path.join(self.host_home, ".local", "bin", "agy")
        with open(self.fake_agy, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "if len(sys.argv) >= 3 and sys.argv[1] == 'conversations' and sys.argv[2] == 'clean':\n"
                "    mode = 'APPLIED' if '--yes' in sys.argv else 'DRY_RUN'\n"
                "    print(f'{mode}: matched 5 conversations in {os.environ.get(\"HOME\")}')\n"
                "    sys.exit(0)\n"
                "print(json.dumps({'argv': sys.argv[1:], 'home': os.environ.get('HOME'), 'acct': os.environ.get('CLHUB_AGY_ACTIVE_ACCOUNT'), 'force_file': os.environ.get('AGY_CLI_FORCE_FILE_TOKEN_STORAGE')}))\n"
            )
        os.chmod(self.fake_agy, 0o755)

        self._orig_env = os.environ.copy()
        os.environ["CLHUB_AGY_REAL_HOME"] = self.host_home
        os.environ["CLHUB_AGY_ACCOUNTS_DIR"] = self.acc_dir
        os.environ["CLHUB_AGY_STATE_FILE"] = os.path.join(self.state_dir, "quota.json")
        os.environ["CLHUB_AGY_PREFERRED_FILE"] = os.path.join(self.state_dir, "preferred_account")
        os.environ["CLHUB_AGY_META_FILE"] = os.path.join(self.state_dir, "agy_accounts_meta.json")
        os.environ["CLHUB_AGY_USAGE_CACHE"] = os.path.join(self.state_dir, "agy_usage_cache.json")
        os.environ["CLHUB_AGY_BIN"] = self.fake_agy

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_env)
        self.tmp.cleanup()

    def _create_isolated(self, name="account2", *, initialized=True, empty_mcp=True):
        acc_home = os.path.join(self.acc_dir, name)
        cli_dir = os.path.join(acc_home, ".gemini", "antigravity-cli")
        cfg_dir = os.path.join(acc_home, ".gemini", "config")
        os.makedirs(cli_dir, exist_ok=True)
        os.makedirs(cfg_dir, exist_ok=True)
        if initialized:
            with open(os.path.join(cli_dir, "jetski_state.pbtxt"), "w", encoding="utf-8") as f:
                f.write("state: ok\n")
            with open(os.path.join(cli_dir, "antigravity-oauth-token"), "w", encoding="utf-8") as f:
                f.write("secret-token-never-touched")
        if empty_mcp:
            open(os.path.join(cfg_dir, "mcp_config.json"), "w", encoding="utf-8").close()
        return acc_home

    def test_validate_account_id(self):
        self.assertEqual(agy_accounts.validate_account_id("account2", for_create=True), "account2")
        self.assertEqual(agy_accounts.validate_account_id("team_01.a", for_create=True), "team_01.a")
        for bad in ("", "../evil", "a/b", ".hidden", "default", "auto", "all"):
            with self.assertRaises(ValueError):
                agy_accounts.validate_account_id(bad, for_create=True)
        self.assertEqual(agy_accounts.validate_account_id("default", for_create=False), "default")

    def test_sync_account_env_links_and_preserves_local_data(self):
        acc_home = self._create_isolated("account2", empty_mcp=True)
        acc_settings = os.path.join(acc_home, ".gemini", "antigravity-cli", "settings.json")
        with open(acc_settings, "w", encoding="utf-8") as f:
            json.dump({"model": "Custom Model", "permissions": {"allow": ["command(pwd)"]}}, f)

        res = agy_accounts.sync_account_env("account2")
        self.assertFalse(res["skipped"])
        self.assertEqual(res["links"][".gemini/GEMINI.md"], "linked")
        self.assertEqual(res["links"][".gemini/skills"], "linked")
        self.assertEqual(res["links"][".gemini/config/mcp_config.json"], "linked")
        self.assertEqual(res["links"][".gitconfig"], "linked")
        self.assertEqual(res["links"][".config/gh"], "linked")
        self.assertEqual(res["settings"], "synced")

        # Token file remains untouched and isolated
        token_path = os.path.join(acc_home, ".gemini", "antigravity-cli", "antigravity-oauth-token")
        self.assertFalse(os.path.islink(token_path))
        with open(token_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "secret-token-never-touched")

        # Isolated settings keeps its own model while inheriting colorScheme & merging permissions
        with open(acc_settings, encoding="utf-8") as f:
            merged = json.load(f)
        self.assertEqual(merged["model"], "Custom Model")
        self.assertEqual(merged["colorScheme"], "dark")
        self.assertIn("command(pwd)", merged["permissions"]["allow"])
        self.assertIn("command(git status)", merged["permissions"]["allow"])
        self.assertIn("/tmp/ws1", merged["trustedWorkspaces"])

        # Re-sync is idempotent
        res2 = agy_accounts.sync_account_env("account2")
        self.assertEqual(res2["links"][".gemini/GEMINI.md"], "ok")
        self.assertEqual(res2["settings"], "ok")

        # Non-empty local file is never overwritten
        acc3 = self._create_isolated("account3", empty_mcp=False)
        local_mcp = os.path.join(acc3, ".gemini", "config", "mcp_config.json")
        with open(local_mcp, "w", encoding="utf-8") as f:
            f.write('{"custom": true}')
        res3 = agy_accounts.sync_account_env("account3")
        self.assertEqual(res3["links"][".gemini/config/mcp_config.json"], "preserved_local")
        self.assertFalse(os.path.islink(local_mcp))

    def test_pick_account_auto_respects_preferred_cooldown_waterline_and_disabled(self):
        self._create_isolated("account2")
        self._create_isolated("account3")

        # Preferred healthy -> picks preferred
        with open(os.environ["CLHUB_AGY_PREFERRED_FILE"], "w", encoding="utf-8") as f:
            f.write("default\n")
        with open(os.environ["CLHUB_AGY_USAGE_CACHE"], "w", encoding="utf-8") as f:
            json.dump(
                {
                    "accounts": {
                        "default": {"fetched_at": time.time(), "buckets": {"gemini-5h": {"remaining_fraction": 0.60}, "gemini-weekly": {"remaining_fraction": 0.80}}},
                        "account2": {"fetched_at": time.time(), "buckets": {"gemini-5h": {"remaining_fraction": 0.90}, "gemini-weekly": {"remaining_fraction": 0.95}}},
                        "account3": {"fetched_at": time.time(), "buckets": {"gemini-5h": {"remaining_fraction": 0.50}, "gemini-weekly": {"remaining_fraction": 0.70}}},
                    }
                },
                f,
            )
        acc, reason = agy_accounts.pick_account("auto")
        self.assertEqual(acc["id"], "default")
        self.assertIn("preferred", reason)

        # Unrelated 3p (claude/gpt) cooldown on preferred account must NOT cause false fallback
        with open(os.environ["CLHUB_AGY_STATE_FILE"], "w", encoding="utf-8") as f:
            json.dump({"accounts": {"default": {"claude-opus-4-6-thinking": {"reset_at": time.time() + 600}}}}, f)
        acc, reason = agy_accounts.pick_account("auto")
        self.assertEqual(acc["id"], "default")
        self.assertIn("preferred", reason)

        # Default Gemini cooling -> switches to fullest healthy alternate (account2)
        with open(os.environ["CLHUB_AGY_STATE_FILE"], "w", encoding="utf-8") as f:
            json.dump({"accounts": {"default": {"gemini-4-neon-high": {"reset_at": time.time() + 600}}}}, f)
        acc, reason = agy_accounts.pick_account("auto")
        self.assertEqual(acc["id"], "account2")
        self.assertIn("healthy-alternate", reason)

        # Disable account2 -> skips account2, picks account3 (and bridge.get_agy_accounts skips it too)
        agy_accounts.update_account_meta("account2", note="备用2", disabled=True)
        acc, _ = agy_accounts.pick_account("auto")
        self.assertEqual(acc["id"], "account3")
        bridge_ids = [a["id"] for a in bridge.get_agy_accounts()]
        self.assertNotIn("account2", bridge_ids)
        self.assertIn("account3", bridge_ids)

    def test_clean_dry_run_vs_apply_and_log_pruning(self):
        acc_home = self._create_isolated("account2")
        log_dir = os.path.join(acc_home, ".gemini", "antigravity-cli", "log")
        os.makedirs(log_dir, exist_ok=True)
        old_log = os.path.join(log_dir, "cli-20260101_000000.log")
        new_log = os.path.join(log_dir, "cli-20261201_000000.log")
        keep_other = os.path.join(log_dir, "other.txt")
        for p in (old_log, new_log, keep_other):
            with open(p, "w", encoding="utf-8") as f:
                f.write("x" * 1024)
        old_ts = time.time() - (15 * 86400)
        os.utime(old_log, (old_ts, old_ts))
        os.utime(keep_other, (old_ts, old_ts))

        # Dry run must not delete anything
        dry = agy_accounts.clean_account("account2", older_than="7d", keep_recent=10, logs_days=7, apply=False)
        self.assertIn("DRY_RUN:", dry["conversations_output"])
        self.assertEqual(dry["logs_matched"], 1)
        self.assertEqual(dry["logs_deleted"], 0)
        self.assertTrue(os.path.exists(old_log))

        # Apply deletes only old cli-*.log
        applied = agy_accounts.clean_account("account2", older_than="7d", keep_recent=10, logs_days=7, apply=True)
        self.assertIn("APPLIED:", applied["conversations_output"])
        self.assertEqual(applied["logs_deleted"], 1)
        self.assertFalse(os.path.exists(old_log))
        self.assertTrue(os.path.exists(new_log))
        self.assertTrue(os.path.exists(keep_other))

    def test_statusline_script_output(self):
        agy_accounts.update_account_meta("account2", note="备用号")
        with open(os.environ["CLHUB_AGY_USAGE_CACHE"], "w", encoding="utf-8") as f:
            json.dump(
                {
                    "accounts": {
                        "account2": {
                            "fetched_at": time.time(),
                            "buckets": {
                                "gemini-5h": {"remaining_fraction": 0.85, "disabled": False},
                                "gemini-weekly": {"remaining_fraction": 0.92, "disabled": False},
                            },
                        }
                    }
                },
                f,
            )
        env = os.environ.copy()
        env["CLHUB_AGY_ACTIVE_ACCOUNT"] = "account2"
        payload = json.dumps({"cwd": "/Users/test/my-project", "model": {"id": "gemini-4-neon-high"}})
        res = subprocess.run(
            ["bash", os.path.join(REPO_DIR, "agy-account-statusline.sh")],
            input=payload,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("AGY:account2(备用号)", res.stdout)
        self.assertIn("5h 85%", res.stdout)
        self.assertIn("wk 92%", res.stdout)
        self.assertIn("[my-project]", res.stdout)

    def test_clhub_cli_agy_run_and_doctor(self):
        self._create_isolated("account2")
        env = os.environ.copy()
        env["HOME"] = self.host_home

        # agy-doctor --no-live --json
        doc_res = subprocess.run(
            [os.path.join(REPO_DIR, "clhub"), "agy-doctor", "--no-live", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(doc_res.stdout)
        ids = [a["id"] for a in doc["accounts"]]
        self.assertEqual(ids, ["default", "account2"])

        # agy-run account2 invokes fake agy with isolated HOME + statusLine --settings
        run_res = subprocess.run(
            [os.path.join(REPO_DIR, "clhub"), "agy-run", "account2", "--", "-p", "hi"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        launched = json.loads(run_res.stdout)
        self.assertEqual(launched["acct"], "account2")
        self.assertEqual(launched["force_file"], "1")
        self.assertEqual(launched["home"], os.path.join(self.acc_dir, "account2"))
        self.assertIn("--settings", launched["argv"])
        self.assertIn("-p", launched["argv"])
        self.assertIn("hi", launched["argv"])


if __name__ == "__main__":
    unittest.main()

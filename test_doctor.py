"""Unit and CLI integration tests for clhub doctor (`doctor.py`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import config_snapshot
import doctor
import upgrade

ROOT = Path(__file__).resolve().parent


class TestDoctorDiagnostics(unittest.TestCase):
    def _setup_fake_home(self, home: Path, *, link_ok: bool = True, loose_key: bool = False, loose_token: bool = False) -> None:
        bin_dir = home / ".local" / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        if link_ok:
            (bin_dir / "clhub").symlink_to(ROOT / "clhub")
            (bin_dir / "clagy").symlink_to(ROOT / "clhub")

        keys_dir = home / ".config" / "clhub" / "keys"
        keys_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(keys_dir, 0o700)
        ds_key = keys_dir / "deepseek"
        ds_key.write_text("sk-super-secret-value-12345\n", encoding="utf-8")
        os.chmod(ds_key, 0o644 if loose_key else 0o600)

        agy_dir = home / ".claude-agy"
        agy_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(agy_dir, 0o700)
        tok = agy_dir / "bridge_token"
        tok.write_text("bridge-secret-token-xyz\n", encoding="utf-8")
        os.chmod(tok, 0o644 if loose_token else 0o600)

    def setUp(self) -> None:
        # Point the manifest cache at a private temp file so doctor reports under
        # test read this repo's compatibility.json, never the host's stale cache.
        self._cache_dir = tempfile.TemporaryDirectory()
        self._cache_env = mock.patch.dict(
            os.environ,
            {"CLHUB_COMPAT_CACHE_FILE": str(Path(self._cache_dir.name) / "compatibility_cache.json")},
        )
        self._cache_env.start()
        self.addCleanup(self._cache_env.stop)
        self.addCleanup(self._cache_dir.cleanup)
        # Block host provider API keys so provider inspection only sees the fake home.
        host_keys = {
            str(p["key_env"]): ""
            for p in json.loads(
                (Path(__file__).resolve().parent / "providers.json").read_text(encoding="utf-8")
            )["providers"]
            if p.get("key_env")
        }
        self._host_keys_patch = mock.patch.dict(os.environ, host_keys)
        self._host_keys_patch.start()
        self.addCleanup(self._host_keys_patch.stop)

    def _ok_claude(self, version: str | None = None) -> dict:
        ver = version or upgrade.load_local_manifest(ROOT)["claude_cli"]["recommended"]
        return {
            "installed": True,
            "bin_path": "/tmp/bin/claude",
            "real_path": "/tmp/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
            "version": ver,
            "install_method": "npm",
            "npm_prefix": "/tmp",
        }

    def test_collect_doctor_report_healthy_and_never_leaks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            snap_dir = tmp_path / "snaps"
            state_file = tmp_path / "au_state.json"
            plist = tmp_path / "com.clhub.auto-update.plist"
            self._setup_fake_home(home, link_ok=True, loose_key=False, loose_token=False)

            config_snapshot.create_snapshot(
                label="baseline",
                repo_dir=ROOT,
                home_dir=home,
                snapshot_dir=snap_dir,
            )
            fp = doctor.compute_bridge_fingerprint(ROOT)

            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude()), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value={"status": "ok", "fingerprint": fp, "active_requests": 0}
            ):
                report = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=ROOT,
                    home_dir=home,
                    snapshot_dir=snap_dir,
                    auto_update_state_file=state_file,
                    launch_agent_plist=plist,
                )

            self.assertEqual(report["overall_status"], "ok")
            self.assertEqual(report["summary"], {"ok": 5, "warn": 0, "fail": 0})
            self.assertTrue(report["sections"]["bridge"]["running"])
            self.assertTrue(report["sections"]["bridge"]["fingerprint_match"])
            self.assertEqual(report["sections"]["maintenance"]["snapshot_count"], 1)

            rendered_json = json.dumps(report, ensure_ascii=False)
            rendered_text = doctor.format_doctor_report(report)
            for secret in ("sk-super-secret-value-12345", "bridge-secret-token-xyz"):
                self.assertNotIn(secret, rendered_json)
                self.assertNotIn(secret, rendered_text)
            self.assertIn("CLHUB DOCTOR (OK)", rendered_text)

    def test_doctor_detects_stale_bridge_loose_permissions_and_missing_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            snap_dir = tmp_path / "snaps"
            self._setup_fake_home(home, link_ok=False, loose_key=True, loose_token=True)

            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude()), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value={"status": "ok", "fingerprint": "deadbeef", "active_requests": 2}
            ):
                report = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=ROOT,
                    home_dir=home,
                    snapshot_dir=snap_dir,
                    auto_update_state_file=tmp_path / "au.json",
                    launch_agent_plist=tmp_path / "missing.plist",
                )

            self.assertEqual(report["overall_status"], "warn")
            self.assertEqual(report["sections"]["installation"]["status"], "warn")
            self.assertEqual(report["sections"]["bridge"]["status"], "warn")
            self.assertFalse(report["sections"]["bridge"]["fingerprint_match"])
            self.assertEqual(report["sections"]["bridge"]["active_requests"], 2)
            self.assertEqual(report["sections"]["providers"]["status"], "warn")
            self.assertTrue(any("chmod 600" in w for w in report["sections"]["providers"]["permission_warnings"]))
            self.assertTrue(any("clhub bridge restart" in r for r in report["recommendations"]))
            self.assertTrue(any("snapshot create" in r for r in report["recommendations"]))

    def test_doctor_fails_when_claude_cli_missing_or_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            self._setup_fake_home(home, link_ok=True)
            missing_claude = {
                "installed": False,
                "bin_path": None,
                "real_path": None,
                "version": None,
                "install_method": "missing",
                "npm_prefix": None,
            }
            with mock.patch.object(upgrade, "detect_claude_cli", return_value=missing_claude), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value=None
            ):
                report = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=ROOT,
                    home_dir=home,
                    snapshot_dir=tmp_path / "snaps",
                    auto_update_state_file=tmp_path / "au.json",
                    launch_agent_plist=tmp_path / "missing.plist",
                )
            self.assertEqual(report["overall_status"], "fail")
            self.assertEqual(report["sections"]["compatibility"]["status"], "fail")
            self.assertTrue(any("upgrade --claude-only" in r for r in report["recommendations"]))

    def test_clhub_doctor_cli_end_to_end(self) -> None:
        clhub_bin = str(ROOT / "clhub")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = dict(
                os.environ,
                HOME=str(tmp_path / "home"),
                CLHUB_OFFLINE="1",
                CLHUB_COMPAT_CACHE_FILE=str(tmp_path / "cache.json"),
                CLHUB_SNAPSHOT_DIR=str(tmp_path / "snaps"),
                CLHUB_AUTO_UPDATE_STATE_FILE=str(tmp_path / "au.json"),
                CLHUB_LAUNCH_AGENT_PLIST=str(tmp_path / "au.plist"),
            )
            (tmp_path / "home").mkdir()
            res = subprocess.run(
                [clhub_bin, "doctor", "--offline", "--no-bridge", "--json"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertIn(res.returncode, (0, 1), res.stderr)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["schema_version"], 1)
            self.assertIn("installation", payload["sections"])
            self.assertIn("compatibility", payload["sections"])
            self.assertIn("bridge", payload["sections"])
            self.assertIn("providers", payload["sections"])
            self.assertIn("maintenance", payload["sections"])
            self.assertFalse(payload["sections"]["bridge"]["checked"])

    def test_doctor_warns_on_open_circuit_breakers(self) -> None:
        from clhub_bridge.breaker import CircuitBreaker, ErrorKind

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            self._setup_fake_home(home, link_ok=True)
            breaker_file = home / ".claude-agy" / "breaker.json"
            cb = CircuitBreaker(state_path=str(breaker_file))
            cb.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, retry_after=600, reason="429")

            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude()), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value=None
            ):
                report = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=ROOT,
                    home_dir=home,
                    snapshot_dir=tmp_path / "snaps",
                    auto_update_state_file=tmp_path / "au.json",
                    launch_agent_plist=tmp_path / "missing.plist",
                )
            self.assertEqual(report["overall_status"], "warn")
            self.assertEqual(report["sections"]["bridge"]["status"], "warn")
            self.assertEqual(report["sections"]["bridge"]["open_breakers"], ["gemini"])
            self.assertTrue(any("clhub bridge breaker reset gemini" in r for r in report["recommendations"]))

    def test_doctor_inspects_ingress_ledger_and_budget_readonly(self) -> None:
        from clhub_bridge import budget as clhub_budget
        from clhub_bridge.ledger import UsageLedger

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            snap_dir = tmp_path / "snaps"
            self._setup_fake_home(home, link_ok=True)
            config_snapshot.create_snapshot(
                label="baseline",
                repo_dir=ROOT,
                home_dir=home,
                snapshot_dir=snap_dir,
            )

            ledger_file = home / ".claude-agy" / "ledger.sqlite3"
            budget_file = home / ".config" / "clhub" / "budgets.json"
            fp = doctor.compute_bridge_fingerprint(ROOT)
            health_ok = {
                "status": "ok",
                "fingerprint": fp,
                "active_requests": 0,
                "ingress_endpoints": ["/v1/messages", "/v1/chat/completions", "/v1/responses"],
            }
            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude()), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value=health_ok
            ):
                rep_empty = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=ROOT,
                    home_dir=home,
                    snapshot_dir=snap_dir,
                    auto_update_state_file=tmp_path / "au.json",
                    launch_agent_plist=tmp_path / "missing.plist",
                )
            self.assertFalse(ledger_file.exists())
            self.assertFalse(budget_file.exists())
            self.assertEqual(rep_empty["overall_status"], "ok")
            self.assertEqual(
                rep_empty["sections"]["bridge"]["ingress_endpoints"],
                ["/v1/messages", "/v1/chat/completions", "/v1/responses"],
            )
            self.assertFalse(rep_empty["sections"]["bridge"]["ledger"]["present"])
            self.assertFalse(rep_empty["sections"]["bridge"]["budget"]["present"])

            lg = UsageLedger(db_path=str(ledger_file))
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                task_id="TASK-A",
                input_tokens=1000,
                output_tokens=500,
                cost_usd=0.0025,
            )
            cfg = clhub_budget.default_budget_config()
            cfg["daily_usd"] = 1.0
            cfg["tasks"] = {"TASK-A": {"limit_usd": 0.5, "action": "block"}}
            clhub_budget.save_budget_config(cfg, config_path=str(budget_file))

            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude()), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value=health_ok
            ):
                rep_active = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=ROOT,
                    home_dir=home,
                    snapshot_dir=snap_dir,
                    auto_update_state_file=tmp_path / "au.json",
                    launch_agent_plist=tmp_path / "missing.plist",
                )
            self.assertEqual(rep_active["overall_status"], "ok")
            self.assertEqual(rep_active["sections"]["bridge"]["ledger"]["requests_24h"], 1)
            self.assertAlmostEqual(rep_active["sections"]["bridge"]["ledger"]["cost_24h_usd"], 0.0025, places=6)
            self.assertTrue(rep_active["sections"]["bridge"]["budget"]["active"])
            self.assertFalse(rep_active["sections"]["bridge"]["budget"]["daily_exceeded"])
            self.assertEqual(rep_active["sections"]["bridge"]["budget"]["exceeded_tasks"], [])
            rendered = doctor.format_doctor_report(rep_active)
            self.assertIn("/v1/responses", rendered)
            self.assertIn("ledger (24h)", rendered)
            self.assertIn("budget        : ACTIVE", rendered)

            cfg["tasks"]["TASK-A"]["limit_usd"] = 0.001
            clhub_budget.save_budget_config(cfg, config_path=str(budget_file))
            os.chmod(ledger_file, 0o644)
            os.chmod(budget_file, 0o644)

            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude()), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value=health_ok
            ):
                rep_warn = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=ROOT,
                    home_dir=home,
                    snapshot_dir=snap_dir,
                    auto_update_state_file=tmp_path / "au.json",
                    launch_agent_plist=tmp_path / "missing.plist",
                )
            self.assertEqual(rep_warn["overall_status"], "warn")
            self.assertEqual(rep_warn["sections"]["bridge"]["status"], "warn")
            self.assertFalse(rep_warn["sections"]["bridge"]["ledger"]["mode_ok"])
            self.assertFalse(rep_warn["sections"]["bridge"]["budget"]["mode_ok"])
            self.assertEqual(rep_warn["sections"]["bridge"]["budget"]["exceeded_tasks"], ["TASK-A"])
            self.assertTrue(any("chmod 600" in r and "ledger.sqlite3" in r for r in rep_warn["recommendations"]))
            self.assertTrue(any("chmod 600" in r and "budgets.json" in r for r in rep_warn["recommendations"]))
            self.assertTrue(any("clhub budget status" in r for r in rep_warn["recommendations"]))

    def test_doctor_warns_on_release_sync_drift_and_clears_after_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "home"
            snap_dir = tmp_path / "snaps"
            repo_dir = tmp_path / "repo"
            website_dir = tmp_path / "website"
            state_file = tmp_path / "au.json"
            plist = tmp_path / "com.clhub.auto-update.plist"
            self._setup_fake_home(home, link_ok=True, loose_key=False, loose_token=False)
            repo_dir.mkdir(parents=True)
            (repo_dir / "VERSION").write_text((ROOT / "VERSION").read_text(encoding="utf-8"), encoding="utf-8")
            (repo_dir / "providers.json").write_text((ROOT / "providers.json").read_text(encoding="utf-8"), encoding="utf-8")
            manifest = upgrade.load_local_manifest(ROOT)
            manifest["claude_cli"]["recommended"] = "2.1.347"
            (repo_dir / "compatibility.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            (website_dir / "public" / "downloads" / "clhub").mkdir(parents=True)
            (website_dir / "public" / "downloads" / "clhub" / "compatibility.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
            (website_dir / "components").mkdir(parents=True)
            (website_dir / "components" / "ClhubDetailView.tsx").write_text(
                "已验证兼容 Claude Code CLI 2.1.347。\n", encoding="utf-8"
            )
            config_snapshot.create_snapshot(label="baseline", repo_dir=repo_dir, home_dir=home, snapshot_dir=snap_dir)
            upgrade.write_auto_update_state(
                {
                    "schema_version": 1,
                    "last_checked_at": "2026-12-16T04:15:06-08:00",
                    "last_outcome": "upgraded",
                    "installed_version": "2.1.348",
                    "latest_npm_version": "2.1.348",
                    "failed_versions": {},
                    "history": [],
                },
                state_file,
            )
            fp = doctor.compute_bridge_fingerprint(repo_dir)
            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude("2.1.348")), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value={"status": "ok", "fingerprint": fp, "active_requests": 0}
            ):
                rep_drift = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=repo_dir,
                    website_dir=website_dir,
                    home_dir=home,
                    snapshot_dir=snap_dir,
                    auto_update_state_file=state_file,
                    launch_agent_plist=plist,
                )
            self.assertEqual(rep_drift["sections"]["maintenance"]["status"], "warn")
            self.assertTrue(
                any("Release sync drift" in msg for msg in rep_drift["sections"]["maintenance"]["issues"])
            )
            self.assertTrue(any("sync-release" in r for r in rep_drift["recommendations"]))

            upgrade.sync_release_metadata("2.1.348", repo_dir=repo_dir, website_dir=website_dir, updated_at="2026-12-16")
            with mock.patch.object(upgrade, "detect_claude_cli", return_value=self._ok_claude("2.1.348")), mock.patch.object(
                doctor, "_fetch_bridge_health", return_value={"status": "ok", "fingerprint": fp, "active_requests": 0}
            ):
                rep_clean = doctor.collect_doctor_report(
                    offline=True,
                    repo_dir=repo_dir,
                    website_dir=website_dir,
                    home_dir=home,
                    snapshot_dir=snap_dir,
                    auto_update_state_file=state_file,
                    launch_agent_plist=plist,
                )
            self.assertEqual(rep_clean["sections"]["maintenance"]["status"], "ok")
            self.assertEqual(rep_clean["sections"]["compatibility"]["status"], "ok")
            self.assertIsNone(rep_clean["sections"]["maintenance"]["auto_update"]["release_sync_drift"])


if __name__ == "__main__":
    unittest.main()

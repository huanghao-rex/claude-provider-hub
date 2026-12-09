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


if __name__ == "__main__":
    unittest.main()

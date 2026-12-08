"""Unit and CLI tests for config_snapshot.py (isolated non-credential config backup & rollback)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

import config_snapshot

ROOT = Path(__file__).resolve().parent


class TestConfigSnapshot(unittest.TestCase):
    def _seed_fake_home(self, home: Path) -> None:
        cfg = home / ".config" / "clhub"
        keys = cfg / "keys"
        keys.mkdir(parents=True)
        (keys / "deepseek").write_text("sk-secret-do-not-backup", encoding="utf-8")
        (cfg / "auto_update_state.json").write_text(json.dumps({"last_outcome": "upgraded"}), encoding="utf-8")
        (cfg / "compatibility_cache.json").write_text(json.dumps({"cached": True}), encoding="utf-8")

        agy = home / ".claude-agy"
        agy.mkdir()
        (agy / "settings.json").write_text(json.dumps({"model": "gemini-4-hydrogen-medium"}), encoding="utf-8")
        (agy / "preferred_account").write_text("account2\n", encoding="utf-8")
        (agy / "bridge_token").write_text("secret-bridge-token", encoding="utf-8")

        ds = home / ".claude-deepseek"
        ds.mkdir()
        (ds / "settings.json").write_text(json.dumps({"model": "deepseek-chat"}), encoding="utf-8")

        # Sensitive file outside isolation boundary that must never be touched
        (home / ".claude.json").write_text(json.dumps({"host_secret": "untouched"}), encoding="utf-8")

    def test_create_list_restore_excludes_secrets_and_verifies_checksums(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._seed_fake_home(home)

            snap = config_snapshot.create_snapshot(
                label="pre-upgrade",
                home_dir=home,
                repo_dir=ROOT,
                claude_cli_version="2.1.337",
            )
            self.assertEqual(snap["file_count"], 5)
            relpaths = {(f["scope"], f["relpath"]) for f in snap["files"]}
            self.assertIn(("config", "auto_update_state.json"), relpaths)
            self.assertIn(("config", "compatibility_cache.json"), relpaths)
            self.assertIn(("profile:.claude-agy", "settings.json"), relpaths)
            self.assertIn(("profile:.claude-agy", "preferred_account"), relpaths)
            self.assertIn(("profile:.claude-deepseek", "settings.json"), relpaths)

            # Verify no secrets or host config were copied anywhere inside snapshot dir
            snap_dir = Path(snap["snapshot_dir"])
            all_names = [p.name for p in snap_dir.rglob("*")]
            self.assertNotIn("deepseek", all_names)
            self.assertNotIn("bridge_token", all_names)
            self.assertNotIn(".claude.json", all_names)

            # Check 0600 permissions on manifest
            mf_mode = stat.S_IMODE(os.stat(snap_dir / "manifest.json").st_mode)
            self.assertEqual(mf_mode, 0o600)

            # Mutate settings and verify dry-run does not modify them
            agy_settings = home / ".claude-agy" / "settings.json"
            agy_settings.write_text(json.dumps({"model": "broken-model"}), encoding="utf-8")
            dry = config_snapshot.restore_snapshot("latest", dry_run=True, home_dir=home, repo_dir=ROOT)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(json.loads(agy_settings.read_text(encoding="utf-8"))["model"], "broken-model")

            # Actual restore restores settings and creates a pre-restore safety backup
            res = config_snapshot.restore_snapshot(snap["id"], home_dir=home, repo_dir=ROOT)
            self.assertFalse(res["dry_run"])
            self.assertIsNotNone(res["backup_snapshot_id"])
            self.assertEqual(
                json.loads(agy_settings.read_text(encoding="utf-8"))["model"],
                "gemini-4-hydrogen-medium",
            )
            # Host ~/.claude.json and secrets untouched
            self.assertEqual(
                json.loads((home / ".claude.json").read_text(encoding="utf-8"))["host_secret"],
                "untouched",
            )
            self.assertEqual(
                (home / ".config" / "clhub" / "keys" / "deepseek").read_text(encoding="utf-8"),
                "sk-secret-do-not-backup",
            )

    def test_restore_fails_closed_on_tampered_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._seed_fake_home(home)
            snap = config_snapshot.create_snapshot(label="integrity", home_dir=home, repo_dir=ROOT)
            tampered = Path(snap["snapshot_dir"]) / "files" / "profiles" / ".claude-agy" / "settings.json"
            tampered.write_text('{"model": "tampered"}', encoding="utf-8")

            with self.assertRaises(ValueError) as ctx:
                config_snapshot.restore_snapshot(snap["id"], home_dir=home, repo_dir=ROOT)
            self.assertIn("SHA-256 mismatch", str(ctx.exception))

    def test_retention_prunes_oldest_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._seed_fake_home(home)
            ids = []
            for idx in range(4):
                s = config_snapshot.create_snapshot(
                    label=f"s{idx}",
                    home_dir=home,
                    repo_dir=ROOT,
                    max_keep=2,
                )
                ids.append(s["id"])
            remaining = config_snapshot.list_snapshots(home_dir=home)
            self.assertEqual(len(remaining), 2)
            self.assertEqual({r["id"] for r in remaining}, {ids[-1], ids[-2]})

    def test_clhub_snapshot_cli_end_to_end(self) -> None:
        clhub_bin = str(ROOT / "clhub")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._seed_fake_home(home)
            env = dict(os.environ, HOME=str(home), CLHUB_OFFLINE="1", CLHUB_DISABLE_UPDATE_CHECK="1")

            c = subprocess.run(
                [clhub_bin, "snapshot", "create", "--label", "cli-test", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(c.returncode, 0, c.stderr)
            cdata = json.loads(c.stdout)
            sid = cdata["id"]

            ls = subprocess.run(
                [clhub_bin, "snapshot", "list", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ls.returncode, 0, ls.stderr)
            self.assertEqual(len(json.loads(ls.stdout)["snapshots"]), 1)

            show = subprocess.run(
                [clhub_bin, "snapshot", "show", sid, "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(show.returncode, 0, show.stderr)
            self.assertEqual(json.loads(show.stdout)["id"], sid)

            rst = subprocess.run(
                [clhub_bin, "snapshot", "restore", sid, "--dry-run", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(rst.returncode, 0, rst.stderr)
            self.assertTrue(json.loads(rst.stdout)["dry_run"])

            dl = subprocess.run(
                [clhub_bin, "snapshot", "delete", sid, "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dl.returncode, 0, dl.stderr)
            self.assertTrue(json.loads(dl.stdout)["deleted"])


if __name__ == "__main__":
    unittest.main()

"""Unit and CLI integration tests for clhub compatibility & upgrade workflow."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import upgrade

ROOT = Path(__file__).resolve().parent


def _sample_manifest(**overrides) -> dict:
    base = {
        "schema_version": 1,
        "updated_at": "2026-12-07",
        "clhub": {
            "latest": "1.1.0",
            "min_supported": "1.0.0",
            "repo_url": "https://github.com/huangzigen666/claude-provider-hub.git",
            "branch": "main",
            "release_url": "https://github.com/huangzigen666/claude-provider-hub/releases",
            "release_notes": "Test release",
        },
        "claude_cli": {
            "package": "@anthropic-ai/claude-code",
            "recommended": "2.1.290",
            "min_supported": "2.1.200",
            "blocked": ["2.1.288"],
            "blocked_reasons": {"2.1.288": "breaks ANTHROPIC_BASE_URL stream parsing"},
        },
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k].update(v)
        else:
            base[k] = v
    return base


class TestSemverAndManifest(unittest.TestCase):
    def test_semver_comparison_and_prerelease(self) -> None:
        self.assertEqual(upgrade.compare_semver("2.1.287", "2.1.287"), 0)
        self.assertEqual(upgrade.compare_semver("2.1.287", "2.1.290"), -1)
        self.assertEqual(upgrade.compare_semver("2.2.0", "2.1.999"), 1)
        self.assertEqual(upgrade.compare_semver("2.1.287-beta.1", "2.1.287"), -1)
        self.assertEqual(upgrade.compare_semver("2.1.287-beta.2", "2.1.287-beta.10"), -1)
        self.assertIsNone(upgrade.parse_semver("not-a-version"))

    def test_validate_manifest_rejects_disallowed_package_and_bad_url(self) -> None:
        bad_pkg = _sample_manifest(claude_cli={"package": "evil-claude-pkg"})
        with self.assertRaises(ValueError):
            upgrade.validate_manifest(bad_pkg)

        bad_branch = _sample_manifest(clhub={"branch": "main;rm -rf /"})
        with self.assertRaises(ValueError):
            upgrade.validate_manifest(bad_branch)

        with self.assertRaises(ValueError):
            upgrade.validate_manifest_url("http://example.com/compatibility.json")
        self.assertEqual(
            upgrade.validate_manifest_url("http://127.0.0.1:8080/compatibility.json"),
            "http://127.0.0.1:8080/compatibility.json",
        )
        self.assertEqual(
            upgrade.validate_manifest_url("https://raw.githubusercontent.com/org/repo/main/compatibility.json"),
            "https://raw.githubusercontent.com/org/repo/main/compatibility.json",
        )


class TestCompatibilityEvaluation(unittest.TestCase):
    def _claude(self, version: str | None, installed: bool = True, method: str = "npm") -> dict:
        return {
            "installed": installed,
            "bin_path": "/tmp/bin/claude" if installed else None,
            "real_path": "/tmp/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe" if installed else None,
            "version": version,
            "install_method": method if installed else "missing",
            "npm_prefix": "/tmp" if method == "npm" else None,
        }

    def test_all_states(self) -> None:
        m = upgrade.validate_manifest(_sample_manifest())

        ok = upgrade.evaluate_compatibility(m, self._claude("2.1.290"), "1.1.0", "local")
        self.assertEqual(ok["claude_cli"]["state"], "ok")
        self.assertTrue(ok["compatible"])
        self.assertFalse(ok["clhub"]["update_available"])

        upd = upgrade.evaluate_compatibility(m, self._claude("2.1.287"), "1.0.0", "local")
        self.assertEqual(upd["claude_cli"]["state"], "update_available")
        self.assertTrue(upd["compatible"])
        self.assertTrue(upd["clhub"]["update_available"])

        ahead = upgrade.evaluate_compatibility(m, self._claude("2.1.299"), "1.1.0", "local")
        self.assertEqual(ahead["claude_cli"]["state"], "ahead_of_recommended")
        self.assertTrue(ahead["compatible"])
        self.assertTrue(any("rollback 2.1.290" in w for w in ahead["warnings"]))

        blocked = upgrade.evaluate_compatibility(m, self._claude("2.1.288"), "1.1.0", "local")
        self.assertEqual(blocked["claude_cli"]["state"], "blocked")
        self.assertFalse(blocked["compatible"])
        self.assertTrue(any("breaks ANTHROPIC_BASE_URL" in w for w in blocked["warnings"]))

        below = upgrade.evaluate_compatibility(m, self._claude("2.1.100"), "1.1.0", "local")
        self.assertEqual(below["claude_cli"]["state"], "below_min")
        self.assertFalse(below["compatible"])

        missing = upgrade.evaluate_compatibility(m, self._claude(None, installed=False), "1.1.0", "local")
        self.assertEqual(missing["claude_cli"]["state"], "missing")
        self.assertFalse(missing["compatible"])

        old_clhub = upgrade.evaluate_compatibility(m, self._claude("2.1.290"), "0.9.0", "local")
        self.assertTrue(old_clhub["clhub"]["below_min"])
        self.assertFalse(old_clhub["compatible"])


class TestDetectionAndNpmCommand(unittest.TestCase):
    def test_detect_claude_fast_npm_package_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "local"
            pkg_dir = prefix / "lib" / "node_modules" / "@anthropic-ai" / "claude-code"
            bin_dir = prefix / "bin"
            (pkg_dir / "bin").mkdir(parents=True)
            bin_dir.mkdir(parents=True)
            (pkg_dir / "package.json").write_text(
                json.dumps({"name": "@anthropic-ai/claude-code", "version": "2.1.287"}),
                encoding="utf-8",
            )
            real_bin = pkg_dir / "bin" / "claude.exe"
            real_bin.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            real_bin.chmod(0o755)
            link_bin = bin_dir / "claude"
            link_bin.symlink_to(real_bin)

            info = upgrade.detect_claude_cli(str(link_bin), fast=True)
            self.assertTrue(info["installed"])
            self.assertEqual(info["version"], "2.1.287")
            self.assertEqual(info["install_method"], "npm")
            self.assertEqual(os.path.realpath(info["npm_prefix"]), os.path.realpath(str(prefix)))

    def test_build_npm_install_cmd_respects_prefix(self) -> None:
        claude_info = {"npm_prefix": "/custom/prefix"}
        with mock.patch.object(upgrade, "_get_default_npm_prefix", return_value="/usr/local"):
            cmd = upgrade.build_npm_install_cmd("@anthropic-ai/claude-code", "2.1.290", claude_info)
        self.assertIn("--prefix", cmd)
        self.assertIn("/custom/prefix", cmd)
        self.assertEqual(cmd[-1], "@anthropic-ai/claude-code@2.1.290")

        with mock.patch.object(upgrade, "_get_default_npm_prefix", return_value=os.path.realpath("/tmp")):
            cmd_same = upgrade.build_npm_install_cmd(
                "@anthropic-ai/claude-code", "2.1.290", {"npm_prefix": "/tmp"}
            )
        self.assertNotIn("--prefix", cmd_same)


class TestManifestCacheAndRemoteFetch(unittest.TestCase):
    def test_remote_fetch_writes_cache_and_serves_fresh_cache(self) -> None:
        payload = json.dumps(_sample_manifest()).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        try:
            server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError:
            self.skipTest("loopback socket bind not permitted in sandbox")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cache_path = Path(tmp) / "compat_cache.json"
                url = f"http://127.0.0.1:{port}/compatibility.json"
                with mock.patch.dict(
                    os.environ,
                    {"CLHUB_COMPAT_URL": url, "CLHUB_UPDATE_CHECK_TTL": "3600"},
                    clear=False,
                ):
                    manifest, src, err = upgrade.load_manifest(refresh=True, cache_file=cache_path)
                    self.assertEqual(src, "remote")
                    self.assertIsNone(err)
                    self.assertEqual(manifest["claude_cli"]["recommended"], "2.1.290")
                    self.assertTrue(cache_path.is_file())

                    manifest2, src2, err2 = upgrade.load_manifest(refresh=False, cache_file=cache_path)
                    self.assertEqual(src2, "cache")
                    self.assertIsNone(err2)
                    self.assertEqual(manifest2["claude_cli"]["recommended"], "2.1.290")
        finally:
            server.shutdown()
            server.server_close()

    def test_private_github_manifest_falls_back_to_gh_and_git(self) -> None:
        gh_url = upgrade.GITHUB_FALLBACK_MANIFEST_URL
        self.assertEqual(
            upgrade._parse_raw_github_url(gh_url),
            ("huangzigen666", "claude-provider-hub", "main", "compatibility.json"),
        )
        self.assertIsNone(upgrade._parse_raw_github_url(upgrade.DEFAULT_MANIFEST_URL))
        self.assertIsNone(
            upgrade._parse_raw_github_url("https://raw.githubusercontent.com/a/b/main/../secret.json")
        )

        raw_payload = json.dumps(_sample_manifest()).encode("utf-8")
        err_404 = upgrade.urllib.error.HTTPError(
            gh_url, 404, "Not Found", hdrs=None, fp=None
        )

        captured_headers: dict[str, str] = {}

        def fake_urlopen(req, timeout=5.0):
            captured_headers.update(dict(req.header_items()))
            raise err_404

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "test-tok"}, clear=False), mock.patch.object(
            upgrade.urllib.request, "urlopen", side_effect=fake_urlopen
        ), mock.patch.object(
            upgrade, "_fetch_github_manifest_via_gh", return_value=raw_payload
        ) as gh_mock, mock.patch.object(
            upgrade, "_fetch_github_manifest_via_git", return_value=None
        ) as git_mock:
            m = upgrade.fetch_remote_manifest(gh_url)
            self.assertEqual(m["claude_cli"]["recommended"], "2.1.290")
            self.assertEqual(captured_headers.get("Authorization"), "Bearer test-tok")
            gh_mock.assert_called_once()
            git_mock.assert_not_called()

        with mock.patch.object(
            upgrade.urllib.request, "urlopen", side_effect=err_404
        ), mock.patch.object(
            upgrade, "_fetch_github_manifest_via_gh", return_value=None
        ), mock.patch.object(
            upgrade, "_fetch_github_manifest_via_git", return_value=raw_payload
        ) as git_mock:
            m2 = upgrade.fetch_remote_manifest(gh_url)
            self.assertEqual(m2["claude_cli"]["recommended"], "2.1.290")
            git_mock.assert_called_once()

        other_url = "https://raw.githubusercontent.com/other/repo/main/compatibility.json"
        with mock.patch.object(
            upgrade.urllib.request, "urlopen", side_effect=err_404
        ), mock.patch.object(
            upgrade, "_fetch_github_manifest_via_gh", return_value=None
        ), mock.patch.object(
            upgrade, "_fetch_github_manifest_via_git", return_value=raw_payload
        ) as git_mock:
            with self.assertRaises(upgrade.urllib.error.HTTPError):
                upgrade.fetch_remote_manifest(other_url)
            git_mock.assert_not_called()

    def test_load_manifest_falls_back_from_public_url_to_github_and_npm_registry(self) -> None:
        sample = upgrade.validate_manifest(_sample_manifest())
        tried: list[str] = []

        def fake_fetch(url: str, timeout: float = 5.0, repo_dir=None):
            tried.append(url)
            if url == upgrade.DEFAULT_MANIFEST_URL:
                raise RuntimeError("primary unavailable")
            return sample

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "compat_cache.json"
            clean_env = {k: v for k, v in os.environ.items() if k != "CLHUB_COMPAT_URL"}
            with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(
                upgrade, "fetch_remote_manifest", side_effect=fake_fetch
            ):
                m, src, err = upgrade.load_manifest(refresh=True, cache_file=cache_path)
                self.assertEqual(src, "remote")
                self.assertIsNone(err)
                self.assertEqual(m["claude_cli"]["recommended"], "2.1.290")
                self.assertEqual(
                    tried,
                    [upgrade.DEFAULT_MANIFEST_URL, upgrade.GITHUB_FALLBACK_MANIFEST_URL],
                )

        with mock.patch.dict(
            os.environ, {"CLHUB_NPM_REGISTRY": "https://registry.npmmirror.com"}, clear=False
        ), mock.patch.object(upgrade, "_get_default_npm_prefix", return_value=os.path.realpath("/tmp")):
            cmd = upgrade.build_npm_install_cmd(
                "@anthropic-ai/claude-code", "2.1.337", {"npm_prefix": "/tmp"}
            )
            self.assertIn("--registry", cmd)
            self.assertIn("https://registry.npmmirror.com", cmd)

        with mock.patch.dict(
            os.environ, {"CLHUB_NPM_REGISTRY": "http://evil.example"}, clear=False
        ):
            with self.assertRaises(ValueError):
                upgrade.build_npm_install_cmd(
                    "@anthropic-ai/claude-code", "2.1.337", {"npm_prefix": None}
                )


class TestStartupNoticeAndUpgradeCommands(unittest.TestCase):
    def test_check_notice_warns_on_blocked_even_non_tty_and_respects_disable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "compat_cache.json"
            upgrade.write_cache(upgrade.validate_manifest(_sample_manifest()), "https://example/test", cache_path)
            blocked_claude = {
                "installed": True,
                "bin_path": "/tmp/claude",
                "real_path": "/tmp/claude",
                "version": "2.1.288",
                "install_method": "npm",
                "npm_prefix": "/tmp",
            }
            env = {
                "CLHUB_COMPAT_CACHE_FILE": str(cache_path),
                "CLHUB_OFFLINE": "1",
                "CLHUB_UPDATE_CHECK_TTL": "3600",
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                upgrade, "detect_claude_cli", return_value=blocked_claude
            ):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    rc = upgrade.main(["check-notice"])
                self.assertEqual(rc, 0)
                self.assertIn("2.1.288 is blocked", buf.getvalue())

            env["CLHUB_DISABLE_UPDATE_CHECK"] = "1"
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                upgrade, "detect_claude_cli", return_value=blocked_claude
            ):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    rc = upgrade.main(["check-notice"])
                self.assertEqual(rc, 0)
                self.assertEqual(buf.getvalue(), "")

    def test_upgrade_blocks_blocked_version_and_supports_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "compat_cache.json"
            upgrade.write_cache(upgrade.validate_manifest(_sample_manifest()), "https://example/test", cache_path)
            claude_287 = {
                "installed": True,
                "bin_path": "/tmp/bin/claude",
                "real_path": "/tmp/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
                "version": "2.1.287",
                "install_method": "npm",
                "npm_prefix": "/tmp",
            }
            env = {"CLHUB_COMPAT_CACHE_FILE": str(cache_path), "CLHUB_OFFLINE": "1"}
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                upgrade, "detect_claude_cli", return_value=claude_287
            ), mock.patch.object(upgrade, "_get_default_npm_prefix", return_value="/tmp"):
                err_buf = io.StringIO()
                with redirect_stderr(err_buf), redirect_stdout(io.StringIO()):
                    rc_blocked = upgrade.main(["upgrade", "--offline", "--claude-only", "--version", "2.1.288"])
                self.assertEqual(rc_blocked, 1)
                self.assertIn("is blocked", err_buf.getvalue())

                out_buf = io.StringIO()
                err_dry = io.StringIO()
                with mock.patch.object(upgrade.shutil, "which", return_value=None), redirect_stdout(out_buf), redirect_stderr(err_dry):
                    rc_dry = upgrade.main(["upgrade", "--offline", "--claude-only", "--dry-run"])
                self.assertEqual(rc_dry, 0)
                self.assertIn("@anthropic-ai/claude-code@2.1.290", out_buf.getvalue())
                self.assertIn("clhub rollback 2.1.287", out_buf.getvalue())
                self.assertIn("npm not found in PATH", err_dry.getvalue())

    def test_non_git_install_upgrade_guidance(self) -> None:
        manifest = upgrade.validate_manifest(_sample_manifest())
        with tempfile.TemporaryDirectory() as tmp:
            pkg_dir = Path(tmp)
            (pkg_dir / "VERSION").write_text("0.4.1\n", encoding="utf-8")
            ok_old, msgs_old = upgrade._upgrade_clhub_repo(manifest, dry_run=False, repo_dir=pkg_dir)
            self.assertTrue(ok_old)
            joined = "\n".join(msgs_old)
            self.assertIn("v1.1.0", joined)
            self.assertIn("./install.sh", joined)
            self.assertIn("Test release", joined)

            (pkg_dir / "VERSION").write_text("1.1.0\n", encoding="utf-8")
            ok_cur, msgs_cur = upgrade._upgrade_clhub_repo(manifest, dry_run=False, repo_dir=pkg_dir)
            self.assertTrue(ok_cur)
            self.assertIn("already up to date", "\n".join(msgs_cur))

    def test_clhub_cli_subcommands_end_to_end(self) -> None:
        clhub_bin = str(ROOT / "clhub")
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, CLHUB_COMPAT_CACHE_FILE=str(Path(tmp) / "cache.json"), CLHUB_OFFLINE="1")
            ver = subprocess.run([clhub_bin, "version", "--json"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(ver.returncode, 0, ver.stderr)
            vdata = json.loads(ver.stdout)
            self.assertEqual(vdata["clhub"]["current"], upgrade.read_local_clhub_version(ROOT))

            compat = subprocess.run(
                [clhub_bin, "compat", "--offline", "--json"], env=env, capture_output=True, text=True, check=False
            )
            self.assertIn(compat.returncode, (0, 1), compat.stderr)
            cdata = json.loads(compat.stdout)
            self.assertEqual(cdata["claude_cli"]["package"], "@anthropic-ai/claude-code")

            dry = subprocess.run(
                [clhub_bin, "upgrade", "--offline", "--claude-only", "--dry-run"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)

            auto_st = subprocess.run(
                [clhub_bin, "auto-update", "status", "--json"],
                env=dict(
                    env,
                    CLHUB_AUTO_UPDATE_STATE_FILE=str(Path(tmp) / "auto_state.json"),
                    CLHUB_LAUNCH_AGENT_PLIST=str(Path(tmp) / "com.clhub.auto-update.plist"),
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(auto_st.returncode, 0, auto_st.stderr)
            adata = json.loads(auto_st.stdout)
            self.assertEqual(adata["label"], upgrade.AUTO_UPDATE_LABEL)
            self.assertFalse(adata["plist_installed"])


class TestAutoUpdate(unittest.TestCase):
    def _fake_claude(self, version: str) -> dict:
        return {
            "installed": True,
            "bin_path": "/tmp/bin/claude",
            "real_path": "/tmp/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
            "version": version,
            "install_method": "npm",
            "npm_prefix": "/tmp",
        }

    def test_auto_update_upgrades_and_records_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            lock_file = Path(tmp) / "lock"
            calls: list[list[str]] = []
            notifications: list[tuple[str, str]] = []

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="installed", stderr="")

            snap_dir = Path(tmp) / "snapshots"
            env = {"CLHUB_OFFLINE": "1", "CLHUB_SNAPSHOT_DIR": str(snap_dir)}
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                upgrade, "detect_claude_cli", return_value=self._fake_claude("2.1.337")
            ), mock.patch.object(
                upgrade, "query_npm_latest_version", return_value="2.1.338"
            ), mock.patch.object(
                upgrade, "_bridge_has_active_requests", return_value=0
            ), mock.patch.object(
                upgrade, "build_npm_install_cmd", return_value=["npm", "install", "-g", "@anthropic-ai/claude-code@2.1.338"]
            ), mock.patch.object(
                upgrade.subprocess, "run", side_effect=fake_run
            ), mock.patch.object(
                upgrade, "run_core_regression_tests", return_value=(True, ["[OK] all green"])
            ), mock.patch.object(
                upgrade, "_send_macos_notification", side_effect=lambda t, m: notifications.append((t, m))
            ), redirect_stdout(io.StringIO()):
                rc, event = upgrade.run_auto_update(state_file=state_file, lock_file=lock_file)

            self.assertEqual(rc, 0)
            self.assertEqual(event["outcome"], "upgraded")
            self.assertEqual(event["from_version"], "2.1.337")
            self.assertEqual(event["installed_version"], "2.1.338")
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(notifications), 1)
            saved = upgrade.read_auto_update_state(state_file)
            self.assertEqual(saved["last_outcome"], "upgraded")
            self.assertEqual(saved["installed_version"], "2.1.338")
            self.assertTrue(any(p.is_dir() and "pre-auto-update" in p.name for p in snap_dir.iterdir()))

    def test_auto_update_rolls_back_on_test_failure_and_skips_next_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            lock_file = Path(tmp) / "lock"
            installed_ver = ["2.1.337"]
            npm_cmds: list[list[str]] = []

            def fake_build(pkg, ver, _info):
                return ["npm", "install", "-g", f"{pkg}@{ver}"]

            def fake_run(cmd, **_kwargs):
                npm_cmds.append(list(cmd))
                target = cmd[-1].split("@")[-1]
                installed_ver[0] = target
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            env = {"CLHUB_OFFLINE": "1", "CLHUB_SNAPSHOT_DIR": str(Path(tmp) / "snapshots")}
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                upgrade, "detect_claude_cli", side_effect=lambda **_kw: self._fake_claude(installed_ver[0])
            ), mock.patch.object(
                upgrade, "query_npm_latest_version", return_value="2.1.339"
            ), mock.patch.object(
                upgrade, "_bridge_has_active_requests", return_value=0
            ), mock.patch.object(
                upgrade, "build_npm_install_cmd", side_effect=fake_build
            ), mock.patch.object(
                upgrade.subprocess, "run", side_effect=fake_run
            ), mock.patch.object(
                upgrade, "run_core_regression_tests", return_value=(False, ["[FAIL] test_cli_transport failed"])
            ), mock.patch.object(
                upgrade, "_send_macos_notification"
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc, event = upgrade.run_auto_update(state_file=state_file, lock_file=lock_file)
                self.assertEqual(rc, 1)
                self.assertEqual(event["outcome"], "rolled_back")
                self.assertEqual(installed_ver[0], "2.1.337")
                self.assertEqual(len(npm_cmds), 2)
                self.assertTrue(npm_cmds[0][-1].endswith("@2.1.339"))
                self.assertTrue(npm_cmds[1][-1].endswith("@2.1.337"))

                # Next scheduled run must skip the known-failed 2.1.339 without reinstalling.
                rc2, event2 = upgrade.run_auto_update(state_file=state_file, lock_file=lock_file)
                self.assertEqual(rc2, 0)
                self.assertEqual(event2["outcome"], "skipped_failed_version")
                self.assertEqual(len(npm_cmds), 2)

                # Explicit --force retries 2.1.339.
                with mock.patch.object(
                    upgrade, "run_core_regression_tests", return_value=(True, ["[OK] passed on retry"])
                ):
                    rc3, event3 = upgrade.run_auto_update(force=True, state_file=state_file, lock_file=lock_file)
                self.assertEqual(rc3, 0)
                self.assertEqual(event3["outcome"], "upgraded")
                self.assertEqual(installed_ver[0], "2.1.339")
                self.assertNotIn("2.1.339", upgrade.read_auto_update_state(state_file)["failed_versions"])

    def test_auto_update_skips_blocked_up_to_date_busy_and_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            lock_file = Path(tmp) / "lock"
            manifest = {
                "schema_version": 1,
                "updated_at": "2026-12-08T00:00:00Z",
                "clhub": {"latest": "0.4.2", "min_supported": "0.4.0", "branch": "main", "repo_url": "https://example.com"},
                "claude_cli": {
                    "package": "@anthropic-ai/claude-code",
                    "recommended": "2.1.337",
                    "min_supported": "2.1.280",
                    "verified": ["2.1.337"],
                    "blocked": ["2.1.340"],
                    "blocked_reasons": {"2.1.340": "broken stream parser"},
                },
            }
            with mock.patch.object(upgrade, "load_manifest", return_value=(manifest, "local", None)), mock.patch.object(
                upgrade, "detect_claude_cli", return_value=self._fake_claude("2.1.337")
            ), redirect_stdout(io.StringIO()):
                with mock.patch.object(upgrade, "query_npm_latest_version", return_value="2.1.340"):
                    rc, ev = upgrade.run_auto_update(state_file=state_file, lock_file=lock_file)
                    self.assertEqual((rc, ev["outcome"]), (0, "skipped_blocked"))

                with mock.patch.object(upgrade, "query_npm_latest_version", return_value="2.1.337"):
                    rc, ev = upgrade.run_auto_update(state_file=state_file, lock_file=lock_file)
                    self.assertEqual((rc, ev["outcome"]), (0, "up_to_date"))

                with mock.patch.object(upgrade, "query_npm_latest_version", return_value="2.1.341"), mock.patch.object(
                    upgrade, "_bridge_has_active_requests", return_value=2
                ):
                    rc, ev = upgrade.run_auto_update(state_file=state_file, lock_file=lock_file)
                    self.assertEqual((rc, ev["outcome"]), (0, "skipped_busy"))

                # Contended flock skips cleanly.
                import fcntl

                with open(lock_file, "a+", encoding="utf-8") as holder:
                    fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        rc, ev = upgrade.run_auto_update(state_file=state_file, lock_file=lock_file)
                        self.assertEqual((rc, ev["outcome"]), (0, "skipped_locked"))
                    finally:
                        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

    def test_build_launchd_plist_validation_and_contents(self) -> None:
        plist = upgrade.build_launchd_plist(
            hour=4,
            minute=15,
            repo_dir=ROOT,
            log_file=Path("/tmp/test-clhub.log"),
            registry="https://registry.npmmirror.com",
            python_bin="/usr/bin/python3",
            path_env="/Users/test/.local/bin:/usr/bin:/bin",
        )
        self.assertEqual(plist["Label"], upgrade.AUTO_UPDATE_LABEL)
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 4, "Minute": 15})
        self.assertFalse(plist["RunAtLoad"])
        self.assertEqual(plist["ProgramArguments"][-2:], ["auto-update", "run"])
        self.assertEqual(plist["EnvironmentVariables"]["CLHUB_NPM_REGISTRY"], "https://registry.npmmirror.com")
        self.assertEqual(plist["EnvironmentVariables"]["LANG"], "en_US.UTF-8")
        with self.assertRaises(ValueError):
            upgrade.build_launchd_plist(hour=24, minute=0)
        with self.assertRaises(ValueError):
            upgrade.build_launchd_plist(hour=4, minute=60)
        with self.assertRaises(ValueError):
            upgrade.build_launchd_plist(hour=4, minute=15, registry="http://evil.example.com")

    def test_release_sync_drift_detection_and_sync_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "clhub"
            website_dir = tmp_path / "website"
            (repo_dir).mkdir(parents=True)
            (website_dir / "public" / "downloads" / "clhub").mkdir(parents=True)
            (website_dir / "components").mkdir(parents=True)

            manifest = _sample_manifest(claude_cli={"recommended": "2.1.347"})
            (repo_dir / "compatibility.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            (website_dir / "public" / "downloads" / "clhub" / "compatibility.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
            tsx = website_dir / "components" / "ClhubDetailView.tsx"
            tsx.write_text(
                'const zh = "已验证兼容 Claude Code CLI 2.1.347。";\n'
                'const en = "verified on Claude Code CLI 2.1.347.";\n',
                encoding="utf-8",
            )

            drift = upgrade.detect_release_sync_drift("2.1.348", repo_dir=repo_dir, website_dir=website_dir)
            self.assertIsNotNone(drift)
            assert drift is not None
            self.assertEqual(
                drift["stale_targets"],
                ["compatibility.json", "website/compatibility.json", "huanghao.ink/tools/clhub/"],
            )

            dry = upgrade.sync_release_metadata(
                "2.1.348", repo_dir=repo_dir, website_dir=website_dir, updated_at="2026-12-16", dry_run=True
            )
            self.assertEqual(len(dry["updated_files"]), 3)
            self.assertIsNotNone(upgrade.detect_release_sync_drift("2.1.348", repo_dir=repo_dir, website_dir=website_dir))

            applied = upgrade.sync_release_metadata(
                "2.1.348", repo_dir=repo_dir, website_dir=website_dir, updated_at="2026-12-16"
            )
            self.assertEqual(len(applied["updated_files"]), 3)
            self.assertIsNone(upgrade.detect_release_sync_drift("2.1.348", repo_dir=repo_dir, website_dir=website_dir))
            self.assertEqual(tsx.read_text(encoding="utf-8").count("Claude Code CLI 2.1.348"), 2)
            saved_manifest = json.loads((repo_dir / "compatibility.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_manifest["updated_at"], "2026-12-16")
            self.assertEqual(saved_manifest["claude_cli"]["recommended"], "2.1.348")

    def test_auto_update_reports_release_sync_drift_after_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "repo"
            website_dir = tmp_path / "website"
            repo_dir.mkdir(parents=True)
            (website_dir / "public" / "downloads" / "clhub").mkdir(parents=True)
            manifest = _sample_manifest(claude_cli={"recommended": "2.1.347"})
            (repo_dir / "compatibility.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            (website_dir / "public" / "downloads" / "clhub" / "compatibility.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
            state_file = tmp_path / "state.json"
            lock_file = tmp_path / "lock"
            snap_dir = tmp_path / "snapshots"
            env = {"CLHUB_OFFLINE": "1", "CLHUB_SNAPSHOT_DIR": str(snap_dir)}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                upgrade, "detect_claude_cli", return_value=self._fake_claude("2.1.347")
            ), mock.patch.object(
                upgrade, "query_npm_latest_version", return_value="2.1.348"
            ), mock.patch.object(
                upgrade, "_bridge_has_active_requests", return_value=0
            ), mock.patch.object(
                upgrade, "build_npm_install_cmd", return_value=["npm", "install", "-g", "@anthropic-ai/claude-code@2.1.348"]
            ), mock.patch.object(
                upgrade.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
            ), mock.patch.object(
                upgrade, "run_core_regression_tests", return_value=(True, ["[OK] all green"])
            ), mock.patch.object(
                upgrade, "_send_macos_notification"
            ), redirect_stdout(out):
                rc, event = upgrade.run_auto_update(
                    repo_dir=repo_dir, website_dir=website_dir, state_file=state_file, lock_file=lock_file
                )
            self.assertEqual(rc, 0)
            self.assertEqual(event.get("release_sync_drift"), ["compatibility.json", "website/compatibility.json"])
            self.assertIn("release sync drift", out.getvalue())


class TestArchiveUpgrade(unittest.TestCase):
    def _package_files(self, version: str, *, extra_files: dict[str, bytes] | None = None, install_rc: int = 0) -> dict[str, bytes]:
        manifest = _sample_manifest(clhub={"latest": version})
        files: dict[str, bytes] = {
            "VERSION": f"{version}\n".encode("utf-8"),
            "clhub": b"#!/usr/bin/env bash\necho '{\"providers\": [{\"id\": \"deepseek\"}]}'\n",
            "compatibility.json": (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
            "providers.json": json.dumps(
                {"providers": [{"id": "deepseek", "protocol": "anthropic"}]}
            ).encode("utf-8"),
            "install.sh": (
                f"#!/usr/bin/env bash\necho installed-{version} > \"$(dirname \"$0\")/.installed_marker\"\nexit {install_rc}\n"
            ).encode("utf-8"),
            "upgrade.py": f"# upgrade stub {version}\n".encode("utf-8"),
            "clhub_bridge/helper.py": f"VERSION = {version!r}\n".encode("utf-8"),
        }
        if extra_files:
            files.update(extra_files)
        return files

    def _write_install_dir(self, target: Path, version: str) -> None:
        for rel, data in self._package_files(version).items():
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            if rel in upgrade.ARCHIVE_EXECUTABLE_FILES:
                dst.chmod(0o755)

    def _build_tar_gz(self, dest: Path, top_dir: str, files: dict[str, bytes]) -> str:
        with tarfile.open(dest, "w:gz") as tf:
            for rel, data in files.items():
                arcname = f"{top_dir}/{rel}" if top_dir else rel
                info = tarfile.TarInfo(name=arcname)
                info.size = len(data)
                info.mode = 0o755 if rel in upgrade.ARCHIVE_EXECUTABLE_FILES else 0o644
                tf.addfile(info, io.BytesIO(data))
        return hashlib.sha256(dest.read_bytes()).hexdigest()

    def _build_zip(self, dest: Path, top_dir: str, files: dict[str, bytes]) -> str:
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, data in files.items():
                arcname = f"{top_dir}/{rel}" if top_dir else rel
                zi = zipfile.ZipInfo(arcname)
                mode = 0o755 if rel in upgrade.ARCHIVE_EXECUTABLE_FILES else 0o644
                zi.external_attr = (stat.S_IFREG | mode) << 16
                zf.writestr(zi, data)
        return hashlib.sha256(dest.read_bytes()).hexdigest()

    def test_tar_gz_and_zip_in_place_upgrade_with_sha256_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "clhub-install"
            self._write_install_dir(install_dir, "0.5.0")

            tar_path = tmp_path / "clhub-v0.5.1.tar.gz"
            tar_sha = self._build_tar_gz(
                tar_path,
                "clhub-v0.5.1",
                self._package_files("0.5.1", extra_files={"clhub_bridge/new_mod.py": b"X = 1\n"}),
            )

            ok_dry, msgs_dry, tx_dry = upgrade.upgrade_clhub_from_archive(
                tar_path,
                expected_sha256=tar_sha.upper(),
                dry_run=True,
                repo_dir=install_dir,
            )
            self.assertTrue(ok_dry, msgs_dry)
            self.assertIsNone(tx_dry)
            self.assertIn("0.5.0 -> 0.5.1", "\n".join(msgs_dry))
            self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.0")
            self.assertFalse((install_dir / "clhub_bridge" / "new_mod.py").exists())

            ok, msgs, tx = upgrade.upgrade_clhub_from_archive(
                tar_path,
                expected_sha256=tar_sha,
                dry_run=False,
                repo_dir=install_dir,
            )
            try:
                self.assertTrue(ok, msgs)
                self.assertIsNotNone(tx)
                self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.1")
                self.assertTrue((install_dir / "clhub_bridge" / "new_mod.py").is_file())
                self.assertEqual((install_dir / ".installed_marker").read_text(encoding="utf-8").strip(), "installed-0.5.1")
                self.assertTrue(os.access(install_dir / "clhub", os.X_OK))
            finally:
                if tx:
                    tx.cleanup()

            # Upgrade again from opcpay-style zip (top-level claude-provider-hub/).
            zip_path = tmp_path / "claude-provider-hub-v0.5.2.zip"
            zip_sha = self._build_zip(zip_path, "claude-provider-hub", self._package_files("0.5.2"))
            ok2, msgs2, tx2 = upgrade.upgrade_clhub_from_archive(
                zip_path,
                expected_sha256=zip_sha,
                repo_dir=install_dir,
            )
            try:
                self.assertTrue(ok2, msgs2)
                self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.2")
                self.assertEqual((install_dir / ".installed_marker").read_text(encoding="utf-8").strip(), "installed-0.5.2")
            finally:
                if tx2:
                    tx2.cleanup()

    def test_archive_upgrade_fail_closed_security_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "clhub-install"
            self._write_install_dir(install_dir, "0.5.1")

            good_zip = tmp_path / "clhub-v0.5.2.zip"
            good_sha = self._build_zip(good_zip, "clhub-v0.5.2", self._package_files("0.5.2"))

            # Bad SHA-256 format & mismatch
            ok, msgs, _ = upgrade.upgrade_clhub_from_archive(good_zip, expected_sha256="not-hex", repo_dir=install_dir)
            self.assertFalse(ok)
            self.assertIn("Invalid --sha256", "\n".join(msgs))

            ok, msgs, _ = upgrade.upgrade_clhub_from_archive(good_zip, expected_sha256="0" * 64, repo_dir=install_dir)
            self.assertFalse(ok)
            self.assertIn("SHA-256 mismatch", "\n".join(msgs))

            # Path traversal (Zip Slip)
            slip_zip = tmp_path / "slip.zip"
            with zipfile.ZipFile(slip_zip, "w") as zf:
                zf.writestr("../evil.txt", "pwned")
            ok, msgs, _ = upgrade.upgrade_clhub_from_archive(slip_zip, repo_dir=install_dir)
            self.assertFalse(ok)
            self.assertIn("unsafe path", "\n".join(msgs))

            # Symlink in tar.gz
            sym_tar = tmp_path / "sym.tar.gz"
            with tarfile.open(sym_tar, "w:gz") as tf:
                sym = tarfile.TarInfo("clhub-v0.5.2/link")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "/etc/passwd"
                tf.addfile(sym)
            ok, msgs, _ = upgrade.upgrade_clhub_from_archive(sym_tar, repo_dir=install_dir)
            self.assertFalse(ok)
            self.assertIn("disallowed file type", "\n".join(msgs))

            # Forbidden files (.env, .git, .log, .claude.json)
            for bad_rel in (".env", ".git/config", "bridge_debug.log", ".claude.json"):
                bad_zip = tmp_path / f"bad-{bad_rel.replace('/', '_')}.zip"
                self._build_zip(bad_zip, "clhub-v0.5.2", self._package_files("0.5.2", extra_files={bad_rel: b"x"}))
                ok, msgs, _ = upgrade.upgrade_clhub_from_archive(bad_zip, repo_dir=install_dir)
                self.assertFalse(ok, f"{bad_rel} should be rejected")
                self.assertIn("forbidden", "\n".join(msgs))

            # Downgrade blocked without --force, allowed with --force
            old_zip = tmp_path / "clhub-v0.4.0.zip"
            self._build_zip(old_zip, "clhub-v0.4.0", self._package_files("0.4.0"))
            ok, msgs, _ = upgrade.upgrade_clhub_from_archive(old_zip, repo_dir=install_dir)
            self.assertFalse(ok)
            self.assertIn("older than installed", "\n".join(msgs))
            self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.1")

            ok_f, msgs_f, tx_f = upgrade.upgrade_clhub_from_archive(old_zip, force=True, repo_dir=install_dir)
            try:
                self.assertTrue(ok_f, msgs_f)
                self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.4.0")
            finally:
                if tx_f:
                    tx_f.cleanup()

            # Git checkout refused without --force
            (install_dir / ".git").mkdir()
            ok_g, msgs_g, _ = upgrade.upgrade_clhub_from_archive(good_zip, expected_sha256=good_sha, repo_dir=install_dir)
            self.assertFalse(ok_g)
            self.assertIn("git checkout", "\n".join(msgs_g))

    def test_archive_upgrade_rolls_back_on_install_sh_or_verify_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "clhub-install"
            self._write_install_dir(install_dir, "0.5.0")
            orig_helper = (install_dir / "clhub_bridge" / "helper.py").read_text(encoding="utf-8")

            # 1) install.sh returns non-zero -> automatic rollback removes new files and restores old files
            bad_install_zip = tmp_path / "clhub-v0.5.1-bad-install.zip"
            self._build_zip(
                bad_install_zip,
                "clhub-v0.5.1",
                self._package_files(
                    "0.5.1",
                    extra_files={"extra_dir/added.txt": b"temp"},
                    install_rc=1,
                ),
            )
            ok, msgs, tx = upgrade.upgrade_clhub_from_archive(bad_install_zip, repo_dir=install_dir)
            self.assertFalse(ok)
            self.assertIsNone(tx)
            self.assertIn("rolled back", "\n".join(msgs))
            self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.0")
            self.assertEqual((install_dir / "clhub_bridge" / "helper.py").read_text(encoding="utf-8"), orig_helper)
            self.assertFalse((install_dir / "extra_dir" / "added.txt").exists())
            self.assertFalse((install_dir / "extra_dir").exists())

            # 2) CLI flag validation & post-upgrade verification failure rollback via cmd_upgrade
            good_zip = tmp_path / "clhub-v0.5.2.zip"
            self._build_zip(
                good_zip,
                "clhub-v0.5.2",
                self._package_files("0.5.2", extra_files={"new_sub/file.txt": b"added"}),
            )
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_conflict = upgrade.main(["upgrade", "--offline", "--claude-only", "--from-archive", str(good_zip)])
            self.assertEqual(rc_conflict, 1)
            self.assertIn("cannot be combined", err_buf.getvalue())

            err_buf2 = io.StringIO()
            with redirect_stderr(err_buf2):
                rc_sha_only = upgrade.main(["upgrade", "--offline", "--sha256", "0" * 64])
            self.assertEqual(rc_sha_only, 1)
            self.assertIn("requires --from-archive", err_buf2.getvalue())

            with mock.patch.object(upgrade, "REPO_DIR", install_dir), mock.patch.object(
                upgrade, "_verify_after_upgrade", return_value=(False, ["[FAIL] simulated check failure"])
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err_v:
                rc_verify = upgrade.main(
                    ["upgrade", "--offline", "--clhub-only", "--no-snapshot", "--from-archive", str(good_zip)]
                )
            self.assertEqual(rc_verify, 1)
            self.assertIn("Rolled back clhub files", err_v.getvalue())
            self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.0")
            self.assertFalse((install_dir / "new_sub" / "file.txt").exists())


class TestUrlArchiveUpgrade(TestArchiveUpgrade):
    def test_validate_download_url_and_parse_sha256sums(self) -> None:
        safe, host = upgrade.validate_download_url("https://localhost/clhub-v0.5.1.tar.gz")
        self.assertEqual(host, "localhost")
        self.assertTrue(safe.startswith("https://"))

        with self.assertRaises(ValueError):
            upgrade.validate_download_url("https://untrusted.invalid/clhub-v0.5.1.tar.gz")

        with mock.patch.dict(
            os.environ, {"CLHUB_ALLOWED_DOWNLOAD_HOSTS": "mirror.invalid"}, clear=False
        ):
            _, host2 = upgrade.validate_download_url("https://mirror.invalid/clhub-v0.5.1.tar.gz")
            self.assertEqual(host2, "mirror.invalid")

        sums_text = (
            "# comment\n"
            f"{'A' * 64}  ./clhub-v0.5.1.tar.gz\n"
            f"{'b' * 64} *clhub-v0.5.1.zip\n"
            "bad-line\n"
        )
        parsed = upgrade.parse_sha256sums(sums_text)
        self.assertEqual(parsed["clhub-v0.5.1.tar.gz"], "a" * 64)
        self.assertEqual(parsed["clhub-v0.5.1.zip"], "b" * 64)

    def test_from_url_auto_discovers_sibling_sha256sums_and_upgrades(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "clhub-install"
            self._write_install_dir(install_dir, "0.5.0")

            tar_path = tmp_path / "clhub-v0.5.1.tar.gz"
            tar_sha = self._build_tar_gz(tar_path, "clhub-v0.5.1", self._package_files("0.5.1"))
            tar_bytes = tar_path.read_bytes()
            sums_bytes = f"{tar_sha}  clhub-v0.5.1.tar.gz\n".encode("utf-8")

            archive_url = "https://localhost/releases/v0.5.1/clhub-v0.5.1.tar.gz"
            sums_url = "https://localhost/releases/v0.5.1/SHA256SUMS"

            def fake_download(url: str, *, max_bytes: int, timeout: float = 30.0) -> bytes:
                if url == sums_url:
                    return sums_bytes
                if url == archive_url:
                    return tar_bytes
                raise RuntimeError(f"Unexpected URL: {url}")

            with mock.patch.object(upgrade, "_download_bytes", side_effect=fake_download):
                ok_dry, msgs_dry, tx_dry = upgrade.upgrade_clhub_from_url(
                    archive_url, dry_run=True, repo_dir=install_dir
                )
                self.assertTrue(ok_dry, msgs_dry)
                self.assertIsNone(tx_dry)
                self.assertIn("Auto-resolved expected SHA-256", "\n".join(msgs_dry))
                self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.0")

                ok, msgs, tx = upgrade.upgrade_clhub_from_url(
                    archive_url, dry_run=False, repo_dir=install_dir
                )
                try:
                    self.assertTrue(ok, msgs)
                    self.assertIsNotNone(tx)
                    self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.1")
                    self.assertEqual(
                        (install_dir / ".installed_marker").read_text(encoding="utf-8").strip(),
                        "installed-0.5.1",
                    )
                finally:
                    if tx:
                        tx.cleanup()

    def test_from_url_fail_closed_on_missing_or_mismatched_sha256sums(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "clhub-install"
            self._write_install_dir(install_dir, "0.5.0")

            zip_path = tmp_path / "clhub-v0.5.1.zip"
            zip_sha = self._build_zip(zip_path, "clhub-v0.5.1", self._package_files("0.5.1"))
            zip_bytes = zip_path.read_bytes()

            archive_url = "https://localhost/releases/clhub-v0.5.1.zip"
            custom_sums_url = "https://localhost/checksums/custom.sha256"

            def fake_no_sums(url: str, *, max_bytes: int, timeout: float = 30.0) -> bytes:
                if url == archive_url:
                    return zip_bytes
                raise RuntimeError("404 Not Found")

            with mock.patch.object(upgrade, "_download_bytes", side_effect=fake_no_sums):
                ok_fail, msgs_fail, _ = upgrade.upgrade_clhub_from_url(archive_url, repo_dir=install_dir)
                self.assertFalse(ok_fail)
                self.assertIn("Unable to verify checksum", "\n".join(msgs_fail))

                ok_force, msgs_force, tx_f = upgrade.upgrade_clhub_from_url(
                    archive_url, force=True, dry_run=True, repo_dir=install_dir
                )
                self.assertTrue(ok_force, msgs_force)
                self.assertIsNone(tx_f)

            def fake_bad_sums(url: str, *, max_bytes: int, timeout: float = 30.0) -> bytes:
                if url == custom_sums_url:
                    return f"{'0' * 64}  clhub-v0.5.1.zip\n".encode("utf-8")
                if url == archive_url:
                    return zip_bytes
                raise RuntimeError(f"Unexpected URL: {url}")

            with mock.patch.object(upgrade, "_download_bytes", side_effect=fake_bad_sums):
                ok_bad, msgs_bad, _ = upgrade.upgrade_clhub_from_url(
                    archive_url, sha256sums_url=custom_sums_url, force=True, repo_dir=install_dir
                )
                self.assertFalse(ok_bad)
                self.assertIn("SHA-256 mismatch", "\n".join(msgs_bad))

            def fake_good_sums(url: str, *, max_bytes: int, timeout: float = 30.0) -> bytes:
                if url == custom_sums_url:
                    return f"{zip_sha}  clhub-v0.5.1.zip\n".encode("utf-8")
                if url == archive_url:
                    return zip_bytes
                raise RuntimeError(f"Unexpected URL: {url}")

            with mock.patch.object(upgrade, "_download_bytes", side_effect=fake_good_sums):
                ok_good, msgs_good, tx_g = upgrade.upgrade_clhub_from_url(
                    archive_url, sha256sums_url=custom_sums_url, repo_dir=install_dir
                )
                try:
                    self.assertTrue(ok_good, msgs_good)
                    self.assertEqual(upgrade.read_local_clhub_version(install_dir), "0.5.1")
                finally:
                    if tx_g:
                        tx_g.cleanup()

    def test_from_url_cli_flag_validation(self) -> None:
        url = "https://localhost/releases/v0.5.1/clhub-v0.5.1.tar.gz"
        for argv, expected in (
            (["upgrade", "--from-url", url, "--from-archive", "a.tar.gz"], "mutually exclusive"),
            (["upgrade", "--from-url", url, "--claude-only"], "cannot be combined"),
            (["upgrade", "--from-url", url, "--offline"], "cannot be combined with --offline"),
            (["upgrade", "--sha256sums-url", url], "requires --from-url"),
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = upgrade.main(argv)
            self.assertEqual(rc, 1, f"Expected exit 1 for {argv}")
            self.assertIn(expected, err.getvalue())


    def test_from_url_private_github_release_falls_back_to_gh(self) -> None:
        host = "github.com"
        gh_url = f"https://{host}/owner/repo/releases/download/v0.5.3/SHA256SUMS"
        self.assertEqual(
            upgrade._parse_github_release_asset_url(gh_url),
            ("owner", "repo", "v0.5.3", "SHA256SUMS"),
        )
        self.assertIsNone(upgrade._parse_github_release_asset_url("https://localhost/releases/v0.5.3/SHA256SUMS"))

        http_404 = upgrade.urllib.error.HTTPError(gh_url, 404, "Not Found", {}, io.BytesIO(b""))
        fake_opener = mock.MagicMock()
        fake_opener.open.side_effect = http_404
        with mock.patch.object(upgrade.urllib.request, "build_opener", return_value=fake_opener), mock.patch.object(
            upgrade, "_download_github_release_via_gh", return_value=b"abc  clhub-v0.5.3.tar.gz\n"
        ) as gh_dl:
            data = upgrade._download_bytes(gh_url, max_bytes=4096)
        self.assertEqual(data, b"abc  clhub-v0.5.3.tar.gz\n")
        gh_dl.assert_called_once_with("owner", "repo", "v0.5.3", "SHA256SUMS", max_bytes=4096, timeout=30.0)


if __name__ == "__main__":
    unittest.main()

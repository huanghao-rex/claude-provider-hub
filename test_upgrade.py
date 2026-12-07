"""Unit and CLI integration tests for clhub compatibility & upgrade workflow."""

from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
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

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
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
                with redirect_stdout(out_buf):
                    rc_dry = upgrade.main(["upgrade", "--offline", "--claude-only", "--dry-run"])
                self.assertEqual(rc_dry, 0)
                self.assertIn("@anthropic-ai/claude-code@2.1.290", out_buf.getvalue())
                self.assertIn("clhub rollback 2.1.287", out_buf.getvalue())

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


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Offline unit tests for Phase 6: doctor config/log checks, log rotation, reliability P50/P95, and redacted diag bundle."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tarfile
import tempfile
import time
import unittest
from unittest import mock

from clhub_bridge import dashboard as clhub_dashboard
from clhub_bridge import ledger as clhub_ledger
from clhub_bridge import ops as clhub_ops
import doctor


def _assert_js_lexer_balanced(test_case: unittest.TestCase, html: str) -> None:
    """Verify inline <script> has balanced quotes, template literals, parens, brackets, and braces."""
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
    test_case.assertEqual(len(scripts), 1, "Expected exactly one inline <script> block")
    src = scripts[0]
    i = 0
    n = len(src)
    stack: list[str] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = {")": "(", "]": "[", "}": "{"}
    while i < n:
        ch = src[i]
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i = src.find("\n", i + 2)
            if i == -1:
                break
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            end = src.find("*/", i + 2)
            test_case.assertNotEqual(end, -1, "Unterminated JS block comment")
            i = end + 2
            continue
        if ch in ('"', "'", "`"):
            quote = ch
            i += 1
            while i < n:
                c = src[i]
                if c == "\\":
                    i += 2
                    continue
                if c == quote:
                    break
                if quote != "`" and c == "\n":
                    test_case.fail(f"Unterminated JS string literal ({quote}) before newline at offset {i}")
                i += 1
            else:
                test_case.fail(f"Unterminated JS string literal ({quote}) at EOF")
            i += 1
            continue
        if ch in pairs:
            stack.append(ch)
        elif ch in closing:
            test_case.assertTrue(stack, f"Unmatched closing '{ch}' at offset {i}")
            top = stack.pop()
            test_case.assertEqual(top, closing[ch], f"Mismatched '{top}' vs '{ch}' at offset {i}")
        i += 1
    test_case.assertEqual(stack, [], f"Unclosed JS delimiters at EOF: {stack}")


class TestP6AHealthAndLogRotation(unittest.TestCase):
    def test_doctor_inspects_optional_configs_and_large_bridge_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".config" / "clhub"
            agy_dir = home / ".claude-agy"
            cfg_dir.mkdir(parents=True, mode=0o700)
            agy_dir.mkdir(parents=True, mode=0o700)

            # 1) Absent optional configs and log -> clean OK
            clean = doctor.inspect_bridge(home_dir=home, check_live=False)
            self.assertEqual(clean["status"], "ok")
            self.assertFalse(clean["configs"]["pricing"]["present"])
            self.assertFalse(clean["configs"]["router"]["present"])
            self.assertFalse(clean["configs"]["alerts"]["present"])
            self.assertFalse(clean["bridge_log"]["present"])

            # 2) Valid 0600 configs + small log -> still OK
            pricing = cfg_dir / "pricing.json"
            pricing.write_text('{"deepseek-chat": {"input": 0.2, "output": 0.8}}\n', encoding="utf-8")
            os.chmod(pricing, 0o600)
            router = agy_dir / "router.json"
            router.write_text('{"background": "deepseek,deepseek-chat"}\n', encoding="utf-8")
            os.chmod(router, 0o600)
            alerts = cfg_dir / "alerts.json"
            alerts.write_text('{"enabled": false}\n', encoding="utf-8")
            os.chmod(alerts, 0o600)
            blog = agy_dir / "bridge.log"
            blog.write_text("line 1\nline 2\n", encoding="utf-8")

            ok_res = doctor.inspect_bridge(home_dir=home, check_live=False, bridge_log_warn_bytes=1024)
            self.assertEqual(ok_res["status"], "ok")
            self.assertTrue(ok_res["configs"]["pricing"]["valid"])
            self.assertTrue(ok_res["configs"]["router"]["mode_ok"])
            self.assertFalse(ok_res["bridge_log"]["oversized"])

            # 3) Corrupt JSON + broad permissions + oversized log -> WARN with issues
            pricing.write_text("{broken json", encoding="utf-8")
            os.chmod(router, 0o644)
            blog.write_text("x" * 2048 + "\n", encoding="utf-8")
            warn_res = doctor.inspect_bridge(home_dir=home, check_live=False, bridge_log_warn_bytes=1024)
            self.assertEqual(warn_res["status"], "warn")
            self.assertFalse(warn_res["configs"]["pricing"]["valid"])
            self.assertFalse(warn_res["configs"]["router"]["mode_ok"])
            self.assertTrue(warn_res["bridge_log"]["oversized"])
            joined = "\n".join(warn_res["issues"])
            self.assertIn("Pricing config invalid JSON", joined)
            self.assertIn("Router config permissions too broad", joined)
            self.assertIn("clhub bridge logs --rotate", joined)

    def test_bridge_log_rotation_dry_run_and_atomic_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "bridge.log"
            lines = [f"2026-12-09 12:00:{i:02d} INFO event-{i}" for i in range(50)]
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(log_path, 0o644)

            dry = clhub_ops.rotate_bridge_logs(log_path, keep_lines=10, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["rotated"])
            self.assertEqual(dry["lines_before"], 50)
            self.assertEqual(dry["lines_after"], 10)
            self.assertEqual(dry["dropped_lines"], 40)
            self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 50)

            real = clhub_ops.rotate_bridge_logs(log_path, keep_lines=10, dry_run=False)
            self.assertTrue(real["rotated"])
            self.assertEqual(real["lines_after"], 10)
            self.assertGreater(real["reclaimed_bytes"], 0)
            kept = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(kept[0], "2026-12-09 12:00:40 INFO event-40")
            self.assertEqual(kept[-1], "2026-12-09 12:00:49 INFO event-49")
            self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)

            # CLI dispatch check
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"CLHUB_BRIDGE_LOG": str(log_path)}):
                with contextlib.redirect_stdout(buf):
                    rc = clhub_ops.main(["logs", "--rotate", "--keep-lines", "3", "--json"])
            self.assertEqual(rc, 0)
            cli_data = json.loads(buf.getvalue())
            self.assertEqual(cli_data["lines_after"], 3)
            self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 3)


class TestP6BReliabilityAndDashboard(unittest.TestCase):
    def test_provider_reliability_percentiles_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "ledger.sqlite3")
            lg = clhub_ledger.UsageLedger(db_path=db_path)
            now = time.time()
            # 10 requests for deepseek: latencies 100..1000ms, 2 errors (429, 502)
            for idx in range(1, 11):
                is_err = idx in (9, 10)
                lg.record(
                    provider="deepseek",
                    model="deepseek-chat",
                    input_tokens=100,
                    output_tokens=50,
                    latency_ms=idx * 100,
                    status="error" if is_err else "ok",
                    http_status=429 if idx == 9 else (502 if idx == 10 else 200),
                    retries=2 if idx == 9 else (1 if idx == 5 else 0),
                    paid_fallback=(idx == 10),
                    ts=now - idx,
                )
            lg.record(
                provider="agy",
                model="gemini-4-hydrogen-medium",
                input_tokens=200,
                output_tokens=100,
                latency_ms=420,
                status="ok",
                http_status=200,
                ts=now - 5,
            )

            rel = lg.provider_reliability(since_seconds=3600.0)
            self.assertEqual(len(rel), 2)
            ds = rel[0]
            self.assertEqual(ds["provider"], "deepseek")
            self.assertEqual(ds["requests"], 10)
            self.assertEqual(ds["ok_requests"], 8)
            self.assertEqual(ds["error_requests"], 2)
            self.assertAlmostEqual(ds["success_rate"], 0.8, places=4)
            self.assertEqual(ds["p50_latency_ms"], 500)
            self.assertEqual(ds["p95_latency_ms"], 1000)
            self.assertEqual(ds["avg_latency_ms"], 550)
            self.assertEqual(ds["total_retries"], 3)
            self.assertEqual(ds["paid_fallbacks"], 1)
            self.assertEqual(ds["error_statuses"], {"429": 1, "502": 1})

            txt = clhub_ledger.format_reliability(rel, since_label="1h")
            self.assertIn("CLHUB PROVIDER RELIABILITY & LATENCY", txt)
            self.assertIn("429:1,502:1", txt)

            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"CLHUB_LEDGER_DB": db_path}):
                with contextlib.redirect_stdout(buf):
                    rc = clhub_ledger.main(["reliability", "--since", "24h", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["providers"][0]["provider"], "deepseek")
            self.assertEqual(parsed["providers"][0]["p95_latency_ms"], 1000)

            payload = clhub_dashboard.collect_dashboard_payload(window="7d", ledger=lg)
            self.assertIn("reliability", payload)
            self.assertEqual(payload["reliability"][0]["provider"], "deepseek")

    def test_dashboard_html_has_bilingual_reliability_card_and_valid_js(self) -> None:
        html = clhub_dashboard.render_dashboard_html()
        self.assertIn('id="rel-body"', html)
        self.assertIn('id="rel-pill"', html)
        self.assertIn("renderReliability", html)
        self.assertIn("Provider Reliability & Latency (P50 / P95)", html)
        self.assertIn("厂商可靠性与延迟分布 (P50 / P95)", html)
        _assert_js_lexer_balanced(self, html)


class TestP6CRedactedDiagnosticBundle(unittest.TestCase):
    def test_diagnostic_bundle_contains_expected_files_and_zero_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".local" / "bin").mkdir(parents=True)
            keys_dir = home / ".config" / "clhub" / "keys"
            keys_dir.mkdir(parents=True, mode=0o700)
            agy_dir = home / ".claude-agy"
            agy_dir.mkdir(parents=True, mode=0o700)

            fake_api_key = "sk-" + "dummytest" + "998877665544"
            fake_bridge_tok = "clhub_tok_" + "abcdef1234567890"
            fake_google_key = "AI" + "za" + "DummyKeyMaterial1234567890abcdef"
            fake_webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/" + "dummy-hook-token-xyz987"
            fake_host_claude = "HOST_CLAUDE_JSON_SENTINEL_DO_NOT_LEAK"

            (keys_dir / "deepseek").write_text(fake_api_key, encoding="utf-8")
            os.chmod(keys_dir / "deepseek", 0o600)
            (agy_dir / "bridge_token").write_text(fake_bridge_tok, encoding="utf-8")
            os.chmod(agy_dir / "bridge_token", 0o600)
            (home / ".claude.json").write_text(
                json.dumps({"oauth": fake_host_claude}),
                encoding="utf-8",
            )
            (home / ".config" / "clhub" / "alerts.json").write_text(
                json.dumps({"enabled": True, "webhook_url": fake_webhook}),
                encoding="utf-8",
            )
            os.chmod(home / ".config" / "clhub" / "alerts.json", 0o600)
            (agy_dir / "bridge.log").write_text(
                "\n".join(
                    [
                        f"INFO auth header Authorization: Bearer {fake_api_key}",
                        f"WARN token={fake_bridge_tok} key={fake_google_key}",
                        f"ERROR webhook dispatch failed {fake_webhook}",
                        "INFO normal health ok",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            lg = clhub_ledger.UsageLedger(db_path=str(agy_dir / "ledger.sqlite3"))
            lg.record(provider="deepseek", model="deepseek-chat", latency_ms=250, status="ok")

            bundle_out = Path(tmp) / "out" / "diag.tar.gz"
            with mock.patch("upgrade.detect_claude_cli", return_value={
                "installed": True,
                "version": "2.1.337",
                "path": "/usr/local/bin/claude",
                "install_method": "npm",
            }):
                res = doctor.create_diagnostic_bundle(
                    output_path=bundle_out,
                    offline=True,
                    check_bridge=False,
                    home_dir=home,
                )

            self.assertTrue(bundle_out.is_file())
            self.assertEqual(stat.S_IMODE(bundle_out.stat().st_mode), 0o600)
            self.assertEqual(
                res["files"],
                ["doctor.json", "bridge-logs-tail.txt", "ledger-stats.json", "alerts-status.json"],
            )

            with tarfile.open(bundle_out, "r:gz") as tf:
                names = tf.getnames()
                self.assertEqual(
                    names,
                    ["doctor.json", "bridge-logs-tail.txt", "ledger-stats.json", "alerts-status.json"],
                )
                blobs: dict[str, str] = {}
                for name in names:
                    member = tf.extractfile(name)
                    self.assertIsNotNone(member)
                    text = member.read().decode("utf-8")
                    blobs[name] = text
                    self.assertNotIn(fake_api_key, text, f"API key leaked in {name}")
                    self.assertNotIn(fake_bridge_tok, text, f"Bridge token leaked in {name}")
                    self.assertNotIn(fake_google_key, text, f"Google key leaked in {name}")
                    self.assertNotIn("dummy-hook-token-xyz987", text, f"Webhook secret leaked in {name}")
                    self.assertNotIn(fake_host_claude, text, f"Host ~/.claude.json leaked in {name}")

            doc_data = json.loads(blobs["doctor.json"])
            self.assertEqual(doc_data["schema_version"], 1)
            self.assertIn("configs", doc_data["sections"]["bridge"])
            self.assertIn("bridge_log", doc_data["sections"]["bridge"])

            led_data = json.loads(blobs["ledger-stats.json"])
            self.assertEqual(led_data["stats"]["total_events"], 1)
            self.assertEqual(led_data["reliability_7d"][0]["provider"], "deepseek")

            al_data = json.loads(blobs["alerts-status.json"])
            self.assertNotIn("webhook_url", al_data)
            self.assertTrue(al_data.get("webhook_configured"))

            self.assertIn("<REDACTED>", blobs["bridge-logs-tail.txt"])
            self.assertIn("<REDACTED_WEBHOOK>", blobs["bridge-logs-tail.txt"])


if __name__ == "__main__":
    unittest.main()

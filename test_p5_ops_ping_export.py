"""Offline unit tests for Phase 5 features:
- P5-A: Secret-redacted bridge log inspection (`clhub bridge logs`)
- P5-B: Dashboard manual zero-token ping card + `/dashboard/api/ping` + JS lexer integrity
- P5-C: Zero-modification orchestrator exporters for Aider & OpenAI-compatible SDK/IDE
"""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from clhub_bridge.dashboard import render_dashboard_html
from clhub_bridge.ops import main as ops_main, read_bridge_logs, redact_log_line
from clhub_bridge.orchestrator import (
    build_export_spec,
    format_aider,
    format_openai,
)

REPO_ROOT = Path(__file__).resolve().parent


def _assert_js_lexer_balanced(js: str) -> None:
    i = 0
    n = len(js)
    stack = []
    pairs = {"{": "}", "(": ")", "[": "]"}
    closing = set(pairs.values())
    line = 1
    while i < n:
        ch = js[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch == "/" and i + 1 < n and js[i + 1] == "/":
            while i < n and js[i] != "\n":
                i += 1
            continue
        if ch in ('"', "'", "`"):
            quote = ch
            start_line = line
            i += 1
            while i < n:
                c = js[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "\n":
                    if quote != "`":
                        raise AssertionError(f"Unterminated JS string at line {start_line}")
                    line += 1
                if c == quote:
                    i += 1
                    break
                i += 1
            else:
                raise AssertionError(f"EOF inside JS string started at line {start_line}")
            continue
        if ch in pairs:
            stack.append((ch, line))
        elif ch in closing:
            if not stack or pairs[stack[-1][0]] != ch:
                raise AssertionError(f"Mismatched JS delimiter {ch} at line {line}")
            stack.pop()
        i += 1
    if stack:
        raise AssertionError(f"Unclosed JS delimiters: {stack}")


class TestP5BridgeLogs(unittest.TestCase):
    def test_redact_log_line_scrubs_secrets(self) -> None:
        raw = (
            "Authorization: Bearer sk-live-secret-9876543210abcdef "
            "x-api-key: my-super-secret-key-12345 "
            "token=clhub_tok_abcdef1234567890"
        )
        cleaned = redact_log_line(raw)
        self.assertNotIn("sk-live-secret-9876543210abcdef", cleaned)
        self.assertNotIn("my-super-secret-key-12345", cleaned)
        self.assertNotIn("clhub_tok_abcdef1234567890", cleaned)
        self.assertIn("<REDACTED>", cleaned)

    def test_read_bridge_logs_filters_and_cli_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clhub-p5-logs-") as tmp:
            log_file = Path(tmp) / "bridge.log"
            log_file.write_text(
                "\n".join(
                    [
                        "clhub bridge listening on http://127.0.0.1:58488...",
                        "Usage summary: provider=deepseek in=100 out=20",
                        "WARN [BUDGET_SOFT] provider=deepseek task=T-1 82.0%",
                        "AGY failure: status=502 Bearer sk-secret-token-123456789012",
                        "HTTP 429 rate limit on kimi",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            all_snap = read_bridge_logs(log_file, lines=10, level="all")
            self.assertTrue(all_snap["exists"])
            self.assertEqual(all_snap["total_lines"], 5)
            self.assertEqual(all_snap["matched_lines"], 5)
            self.assertNotIn("sk-secret-token-123456789012", "\n".join(all_snap["lines"]))

            warn_snap = read_bridge_logs(log_file, lines=10, level="warn")
            self.assertEqual(warn_snap["matched_lines"], 3)

            err_snap = read_bridge_logs(log_file, lines=10, level="error")
            self.assertEqual(err_snap["matched_lines"], 2)

            grep_snap = read_bridge_logs(log_file, lines=10, level="all", grep="deepseek")
            self.assertEqual(grep_snap["matched_lines"], 2)

            old_env = os.environ.get("CLHUB_BRIDGE_LOG")
            os.environ["CLHUB_BRIDGE_LOG"] = str(log_file)
            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = ops_main(["logs", "--level", "error", "--lines", "1", "--json"])
                self.assertEqual(rc, 0)
                parsed = json.loads(buf.getvalue())
                self.assertEqual(len(parsed["lines"]), 1)
                self.assertIn("429", parsed["lines"][0])
            finally:
                if old_env is None:
                    os.environ.pop("CLHUB_BRIDGE_LOG", None)
                else:
                    os.environ["CLHUB_BRIDGE_LOG"] = old_env

            missing_snap = read_bridge_logs(Path(tmp) / "does-not-exist.log")
            self.assertFalse(missing_snap["exists"])
            self.assertEqual(missing_snap["lines"], [])


class TestP5DashboardPingAndSyntax(unittest.TestCase):
    def test_dashboard_ping_card_and_js_lexer(self) -> None:
        html = render_dashboard_html()
        for marker in (
            "ping-btn",
            "ping-pill",
            "ping-body",
            "/dashboard/api/ping",
            "runPingProbe",
            "Probe Now",
            "立即探活",
        ):
            self.assertIn(marker, html)
        match = re.search(r"<script>(.*?)</script>", html, re.S)
        self.assertIsNotNone(match)
        _assert_js_lexer_balanced(match.group(1))

    def test_bridge_registers_dashboard_ping_and_live_version(self) -> None:
        src = (REPO_ROOT / "bridge.py").read_text(encoding="utf-8")
        self.assertIn("if clean_path == '/dashboard/api/ping':", src)
        self.assertIn('"version": read_bridge_version()', src)


class TestP5OrchestratorExporters(unittest.TestCase):
    def test_aider_and_openai_exporters(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clhub-p5-export-") as tmp:
            home = Path(tmp)
            tok_dir = home / ".claude-agy"
            tok_dir.mkdir(parents=True)
            (tok_dir / "bridge_token").write_text("clhub_tok_livebridge9999", encoding="utf-8")
            keys_dir = home / ".config" / "clhub" / "keys"
            keys_dir.mkdir(parents=True)
            (keys_dir / "deepseek").write_text("sk-deepseek-real-1234567890", encoding="utf-8")

            redacted = build_export_spec(
                "deepseek",
                task_id="T-9",
                worktree="feat-p5",
                reveal_secrets=False,
                home_dir=home,
                environ={},
            )
            self.assertTrue(redacted["aider"]["supported"])
            self.assertIn("/providers/deepseek/tasks/T-9/wt/feat-p5/v1", redacted["aider"]["base_url"])
            self.assertNotIn("clhub_tok_livebridge9999", redacted["aider"]["oneshot_cmd"])
            self.assertNotIn("clhub_tok_livebridge9999", redacted["openai"]["python_snippet"])
            self.assertIn("OPENAI_BASE_URL", format_openai(redacted))
            self.assertIn("aider --model", format_aider(redacted))

            revealed = build_export_spec(
                "deepseek",
                task_id="T-9",
                worktree="feat-p5",
                reveal_secrets=True,
                home_dir=home,
                environ={},
            )
            self.assertIn("clhub_tok_livebridge9999", revealed["aider"]["oneshot_cmd"])
            self.assertIn("clhub_tok_livebridge9999", revealed["openai"]["python_snippet"])

            codex_spec = build_export_spec("codex", home_dir=home, environ={})
            self.assertFalse(codex_spec["aider"]["supported"])
            self.assertFalse(codex_spec["openai"]["supported"])


if __name__ == "__main__":
    unittest.main()

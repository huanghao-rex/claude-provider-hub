"""Regression tests for Phase 2 Task & Worktree usage/cost ledger (`clhub ledger`)."""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest import mock

import bridge
from clhub_bridge import ledger, orchestrator
from clhub_bridge.ingress import extract_request_context, parse_ingress_route


class _DummyUpstreamResp:
    def __init__(self, body_bytes: bytes) -> None:
        self._buf = io.BytesIO(body_bytes)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_DummyUpstreamResp":
        return self

    def __exit__(self, *args) -> bool:
        return False


class _FakeHandler(bridge.ClagyHandler):
    def __init__(self, path: str, headers: dict, body_dict: dict) -> None:
        self.path = path
        self.headers = headers
        raw = json.dumps(body_dict).encode("utf-8")
        self.headers["Content-Length"] = str(len(raw))
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.connection = None
        self.server = None
        self.status_code = None
        self.response_headers = {}

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, keyword, value):
        self.response_headers[keyword.lower()] = value

    def end_headers(self):
        pass

    def log_message(self, format, *args):
        pass


class TestUsageLedger(unittest.TestCase):
    def test_cost_estimation_and_custom_pricing_override(self) -> None:
        # Subscription & local providers are $0.00 direct spend
        self.assertEqual(
            ledger.estimate_cost_usd("agy", "gemini-4-hydrogen-medium", input_tokens=100_000, output_tokens=50_000),
            0.0,
        )
        self.assertEqual(
            ledger.estimate_cost_usd("ollama", "qwen2.5-coder:32b", input_tokens=100_000, output_tokens=50_000),
            0.0,
        )

        # DeepSeek built-in pricing: $0.27/1M in, $0.07/1M cache_read, $1.10/1M out
        ds_cost = ledger.estimate_cost_usd(
            "deepseek", "deepseek-chat", input_tokens=1_000_000, cache_read_tokens=1_000_000, output_tokens=1_000_000
        )
        self.assertAlmostEqual(ds_cost, 1.44, places=4)

        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / "pricing.json"
            pfile.write_text(json.dumps({"deepseek-chat": {"input": 1.0, "cache_read": 0.1, "output": 2.0}}), encoding="utf-8")
            override_cost = ledger.estimate_cost_usd(
                "deepseek", "deepseek-chat", input_tokens=1_000_000, output_tokens=500_000, pricing_path=str(pfile)
            )
            self.assertAlmostEqual(override_cost, 2.0, places=4)

    def test_extract_request_context_and_route_parsing(self) -> None:
        # URL path segments
        p1 = "/providers/deepseek/tasks/ACM-42/wt/clhub%40main/v1/chat/completions"
        self.assertEqual(parse_ingress_route(p1), ("deepseek", "openai_chat"))
        self.assertEqual(extract_request_context(p1, {}), ("ACM-42", "clhub@main"))

        # Query params
        p2 = "/v1/responses?task_id=Q-9&worktree=repo@feat"
        self.assertEqual(parse_ingress_route(p2), (None, "openai_responses"))
        self.assertEqual(extract_request_context(p2, {}), ("Q-9", "repo@feat"))

        # Header precedence over path & query
        hdrs = {"X-Clhub-Task-Id": "HDR-1", "X-Clhub-Worktree": "hdr@branch"}
        self.assertEqual(extract_request_context(p1, hdrs), ("HDR-1", "hdr@branch"))

        # Default fallback
        self.assertEqual(extract_request_context("/v1/messages", {}), ("unscoped", ""))

    def test_sqlite_ledger_record_aggregate_cli_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "ledger.sqlite3")
            lg = ledger.UsageLedger(db_path=db_path)

            now = time.time()
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                task_id="MUL-101",
                worktree="repo@feat-auth",
                ingress="anthropic_messages",
                input_tokens=50_000,
                cache_read_tokens=150_000,
                output_tokens=10_000,
                latency_ms=420,
                ts=now - 60,
            )
            lg.record(
                provider="agy",
                model="gemini-4-hydrogen-medium",
                task_id="MUL-101",
                worktree="repo@feat-auth",
                ingress="anthropic_messages",
                input_tokens=20_000,
                output_tokens=4_000,
                latency_ms=800,
                ts=now - 30,
            )
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                task_id="OLD-1",
                worktree="repo@old",
                ingress="openai_responses",
                input_tokens=10_000,
                output_tokens=2_000,
                ts=now - 45 * 86400,
            )

            mode = stat.S_IMODE(os.stat(db_path).st_mode)
            self.assertEqual(mode, 0o600)

            s7 = lg.summary(since_seconds=7 * 86400)
            self.assertEqual(s7["totals"]["requests"], 2)
            self.assertEqual(s7["by_task"][0]["task_id"], "MUL-101")
            self.assertEqual(s7["by_worktree"][0]["worktree"], "repo@feat-auth")
            self.assertEqual({r["model"] for r in s7["by_model"]}, {"deepseek-chat", "gemini-4-hydrogen-medium"})
            self.assertEqual(s7["by_ingress"][0]["ingress"], "anthropic_messages")
            self.assertGreater(s7["totals"]["cost_usd"], 0.0)
            rendered_sum = ledger.format_summary(s7, since_label="7d")
            self.assertIn("By Model:", rendered_sum)
            self.assertIn("By Ingress Protocol:", rendered_sum)

            # CLI smoke test across subcommands
            with mock.patch.dict(os.environ, {"CLHUB_LEDGER_DB": db_path}):
                for argv in (
                    ["summary", "--since", "7d", "--json"],
                    ["tasks", "--since", "7d", "--json"],
                    ["worktrees", "--since", "7d", "--json"],
                    ["models", "--since", "7d", "--json"],
                    ["protocols", "--since", "7d", "--json"],
                    ["ingress", "--since", "7d", "--json"],
                    ["tail", "--limit", "5", "--json"],
                    ["export", "--since", "all"],
                ):
                    buf = io.StringIO()
                    with mock.patch("sys.stdout", buf):
                        rc = ledger.main(argv)
                    self.assertEqual(rc, 0)
                    self.assertTrue(buf.getvalue().strip())

                # Verify models & protocols structured JSON keys
                m_buf = io.StringIO()
                with mock.patch("sys.stdout", m_buf):
                    self.assertEqual(ledger.main(["models", "--since", "7d", "--json"]), 0)
                m_data = json.loads(m_buf.getvalue())
                self.assertEqual(len(m_data["models"]), 2)

                p_buf = io.StringIO()
                with mock.patch("sys.stdout", p_buf):
                    self.assertEqual(ledger.main(["protocols", "--since", "all", "--json"]), 0)
                p_data = json.loads(p_buf.getvalue())
                self.assertEqual(
                    {r["ingress"] for r in p_data["protocols"]},
                    {"anthropic_messages", "openai_responses"},
                )

            deleted = lg.prune(keep_days=30)
            self.assertEqual(deleted, 1)
            self.assertEqual(lg.summary(since_seconds=None)["totals"]["requests"], 2)

    def test_bridge_handler_writes_attributed_events_to_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "ledger.sqlite3")
            breaker_file = os.path.join(td, "breaker.json")
            fake_upstream = json.dumps({
                "id": "msg_l1",
                "type": "message",
                "role": "assistant",
                "model": "deepseek-chat",
                "content": [{"type": "text", "text": "LEDGER_OK"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1200, "cache_read_input_tokens": 800, "output_tokens": 300},
            }).encode("utf-8")

            class _FakeOpener:
                def open(self, req, timeout=120):
                    return _DummyUpstreamResp(fake_upstream)

            test_provider = {
                "id": "deepseek",
                "name": "DeepSeek",
                "protocol": "anthropic",
                "auth": "api",
                "base_url": "https://upstream.example.test/anthropic",
                "default_model": "deepseek-chat",
                "models": ["deepseek-chat"],
            }

            with (
                mock.patch.object(bridge, "is_client_disconnected", return_value=False),
                mock.patch.object(bridge, "get_or_create_bridge_token", return_value="local_tok_ledger_123456"),
                mock.patch.object(bridge, "get_provider", return_value=test_provider),
                mock.patch.object(bridge, "get_provider_key", return_value="upstream_stub_val"),
                mock.patch.dict("os.environ", {"CLHUB_BREAKER_STATE_FILE": breaker_file, "CLHUB_LEDGER_DB": db_path}),
                mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            ):
                h = _FakeHandler(
                    "/providers/deepseek/tasks/ISSUE-77/wt/clhub@phase2/v1/responses",
                    {"Host": "127.0.0.1:58488", "x-api-key": "local_tok_ledger_123456"},
                    {"model": "deepseek-chat", "input": "hi"},
                )
                h.do_POST()
                self.assertEqual(h.status_code, 200)

            rows = ledger.UsageLedger(db_path=db_path).recent(limit=5)
            self.assertEqual(len(rows), 1)
            ev = rows[0]
            self.assertEqual(ev["task_id"], "ISSUE-77")
            self.assertEqual(ev["worktree"], "clhub@phase2")
            self.assertEqual(ev["provider"], "deepseek")
            self.assertEqual(ev["ingress"], "openai_responses")
            self.assertEqual(ev["input_tokens"], 1200)
            self.assertEqual(ev["cache_read_tokens"], 800)
            self.assertEqual(ev["output_tokens"], 300)
            self.assertGreater(ev["cost_usd"], 0.0)

    def test_orchestrator_export_emits_custom_headers_for_task_and_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude-agy").mkdir(parents=True)
            (home / ".claude-agy" / "bridge_token").write_text("local_tok_1234567890\n", encoding="utf-8")
            spec = orchestrator.build_export_spec(
                "agy",
                task_id="MUL-88",
                worktree="repo@feat-ledger",
                home_dir=home,
                environ={},
            )
            self.assertEqual(spec["env"]["CLHUB_TASK_ID"], "MUL-88")
            self.assertEqual(spec["env"]["CLHUB_WORKTREE"], "repo@feat-ledger")
            self.assertIn("X-Clhub-Task-Id: MUL-88", spec["env"]["ANTHROPIC_CUSTOM_HEADERS"])
            self.assertIn("X-Clhub-Worktree: repo@feat-ledger", spec["env"]["ANTHROPIC_CUSTOM_HEADERS"])

    def test_ledger_export_csv_json_and_file_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "ledger.sqlite3")
            lg = ledger.UsageLedger(db_path=db_path)
            now = time.time()
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                task_id="EXP-1",
                worktree="repo@main",
                ingress="openai_responses",
                input_tokens=2000,
                output_tokens=500,
                latency_ms=310,
                ts=now - 120,
            )
            lg.record(
                provider="agy",
                model="gemini-4-hydrogen-medium",
                task_id="EXP-2",
                worktree="repo@feat",
                ingress="anthropic_messages",
                input_tokens=4000,
                output_tokens=800,
                latency_ms=650,
                ts=now - 60,
            )

            with mock.patch.dict(os.environ, {"CLHUB_LEDGER_DB": db_path}):
                # JSON export with model filter
                j_buf = io.StringIO()
                with mock.patch("sys.stdout", j_buf):
                    rc = ledger.main(["export", "--format", "json", "--since", "7d", "--model", "deepseek-chat"])
                self.assertEqual(rc, 0)
                j_data = json.loads(j_buf.getvalue())
                self.assertEqual(j_data["window"], "7d")
                self.assertEqual(j_data["count"], 1)
                self.assertEqual(j_data["events"][0]["task_id"], "EXP-1")
                self.assertEqual(j_data["events"][0]["ingress"], "openai_responses")

                # CSV export to stdout (all rows)
                c_buf = io.StringIO()
                with mock.patch("sys.stdout", c_buf):
                    rc = ledger.main(["export", "--format", "csv", "--since", "all"])
                self.assertEqual(rc, 0)
                reader = csv.DictReader(io.StringIO(c_buf.getvalue()))
                self.assertEqual(tuple(reader.fieldnames or ()), ledger.EXPORT_CSV_COLUMNS)
                csv_rows = list(reader)
                self.assertEqual(len(csv_rows), 2)
                self.assertEqual(csv_rows[0]["task_id"], "EXP-1")
                self.assertTrue(csv_rows[0]["ts_iso"].endswith("Z"))
                self.assertEqual(csv_rows[1]["task_id"], "EXP-2")

                # CSV export with empty result still writes header row
                e_buf = io.StringIO()
                with mock.patch("sys.stdout", e_buf):
                    rc = ledger.main(["export", "--format", "csv", "--ingress", "openai_chat"])
                self.assertEqual(rc, 0)
                e_reader = csv.DictReader(io.StringIO(e_buf.getvalue()))
                self.assertEqual(tuple(e_reader.fieldnames or ()), ledger.EXPORT_CSV_COLUMNS)
                self.assertEqual(list(e_reader), [])

                # Export directly to file with 0o600 permissions
                out_csv = os.path.join(td, "exports", "ledger.csv")
                f_buf = io.StringIO()
                with mock.patch("sys.stdout", f_buf):
                    rc = ledger.main(["export", "--format", "csv", "--output", out_csv])
                self.assertEqual(rc, 0)
                self.assertIn("Exported 2 ledger event(s) (csv)", f_buf.getvalue())
                self.assertEqual(stat.S_IMODE(os.stat(out_csv).st_mode), 0o600)
                with open(out_csv, "r", encoding="utf-8") as f:
                    file_rows = list(csv.DictReader(f))
                self.assertEqual(len(file_rows), 2)

    def test_ledger_markdown_report_cli_and_file_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "ledger.sqlite3")
            cfg_budget = os.path.join(td, "budgets.json")
            out_md = os.path.join(td, "daily-report.md")

            lg = ledger.UsageLedger(db_path=db_path)
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                task_id="T-REP",
                worktree="clhub@main",
                ingress="openai_responses",
                input_tokens=10000,
                cache_read_tokens=2000,
                output_tokens=500,
                latency_ms=420,
                cost_usd=0.0034,
            )
            with mock.patch.dict(os.environ, {"CLHUB_LEDGER_DB": db_path, "CLHUB_BUDGET_FILE": cfg_budget}):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = ledger.main(["report", "--since", "7d"])
                self.assertEqual(rc, 0)
                md = buf.getvalue()
                self.assertIn("# clhub Cost & Telemetry Report (7d)", md)
                self.assertIn("## By Provider", md)
                self.assertIn("## By Worktree", md)
                self.assertIn("`clhub@main`", md)
                self.assertIn("## Budget Guardrails", md)
                self.assertIn("$0.0034", md)

                buf2 = io.StringIO()
                with mock.patch("sys.stdout", buf2):
                    rc2 = ledger.main(["report", "--since", "24h", "-o", out_md])
                self.assertEqual(rc2, 0)
                self.assertTrue(os.path.isfile(out_md))
                self.assertEqual(stat.S_IMODE(os.stat(out_md).st_mode), 0o600)
                with open(out_md, "r", encoding="utf-8") as f:
                    self.assertIn("# clhub Cost & Telemetry Report (24h)", f.read())


if __name__ == "__main__":
    unittest.main()

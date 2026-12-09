"""Regression tests for Phase 3 budget guardrails & automatic free-tier downgrade."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from unittest import mock

import bridge
from clhub_bridge import alerts, budget, ledger


class _DummyResp:
    def __init__(self, body_bytes: bytes) -> None:
        self._buf = io.BytesIO(body_bytes)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_DummyResp":
        return self

    def __exit__(self, *args) -> bool:
        return False


class _MemHandler(bridge.ClagyHandler):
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


class TestBudgetGuardrails(unittest.TestCase):
    def test_budget_config_cli_and_zero_cost_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "budgets.json")
            db_path = os.path.join(td, "ledger.sqlite3")
            lg = ledger.UsageLedger(db_path=db_path)
            lg.record(provider="deepseek", model="deepseek-chat", task_id="T-1", cost_usd=1.50)

            with mock.patch.dict(os.environ, {"CLHUB_BUDGET_FILE": cfg_path, "CLHUB_LEDGER_DB": db_path}):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = budget.main(["set", "--daily", "1.0", "--default-task", "0.5", "--action", "block", "--json"])
                self.assertEqual(rc, 0)
                st = json.loads(buf.getvalue())
                self.assertTrue(st["active"])
                self.assertTrue(st["daily_exceeded"])
                self.assertEqual(stat.S_IMODE(os.stat(cfg_path).st_mode), 0o600)

                dec_ds = budget.evaluate_budget("deepseek", "T-1", ledger=lg, config_path=cfg_path)
                self.assertTrue(dec_ds.exceeded)
                self.assertFalse(dec_ds.allowed)
                self.assertEqual(dec_ds.action, "block")
                self.assertEqual(dec_ds.scope, "task")

                # Zero-cost providers are never blocked by USD caps
                self.assertTrue(budget.evaluate_budget("agy", "T-1", ledger=lg, config_path=cfg_path).allowed)
                self.assertTrue(budget.evaluate_budget("ollama", "T-1", ledger=lg, config_path=cfg_path).allowed)

                buf2 = io.StringIO()
                with mock.patch("sys.stdout", buf2):
                    rc2 = budget.main(["clear", "--all", "--json"])
                self.assertEqual(rc2, 0)
                self.assertFalse(json.loads(buf2.getvalue())["active"])

    def test_handler_block_402_and_downgrade_to_local_provider(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "budgets.json")
            db_path = os.path.join(td, "ledger.sqlite3")
            breaker_file = os.path.join(td, "breaker.json")
            tok = "local_tok_unit_budget_123456"

            lg = ledger.UsageLedger(db_path=db_path)
            lg.record(provider="deepseek", model="deepseek-chat", task_id="T-BLK", cost_usd=2.00)
            lg.record(provider="deepseek", model="deepseek-chat", task_id="T-DG", cost_usd=0.80)

            providers_map = {
                "deepseek": {
                    "id": "deepseek",
                    "name": "DeepSeek",
                    "protocol": "anthropic",
                    "auth": "api",
                    "base_url": "https://upstream.example.test/anthropic",
                    "default_model": "deepseek-chat",
                    "models": ["deepseek-chat"],
                },
                "ollama": {
                    "id": "ollama",
                    "name": "Local Ollama",
                    "protocol": "anthropic",
                    "auth": "local",
                    "base_url": "http://localhost:11434",
                    "default_model": "qwen2.5-coder:32b",
                    "models": ["qwen2.5-coder:32b"],
                },
            }

            ollama_body = json.dumps({
                "id": "msg_ol_1",
                "type": "message",
                "role": "assistant",
                "model": "qwen2.5-coder:32b",
                "content": [{"type": "text", "text": "DOWNGRADED_FREE_OK"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 50, "output_tokens": 10},
            }).encode("utf-8")

            captured_urls = []

            class _FakeOpener:
                def open(self, req, timeout=120):
                    captured_urls.append(req.full_url)
                    return _DummyResp(ollama_body)

            env_patch = {
                "CLHUB_BREAKER_STATE_FILE": breaker_file,
                "CLHUB_LEDGER_DB": db_path,
                "CLHUB_BUDGET_FILE": cfg_path,
            }
            with (
                mock.patch.object(bridge, "is_client_disconnected", return_value=False),
                mock.patch.object(bridge, "get_or_create_bridge_token", return_value=tok),
                mock.patch.object(bridge, "get_provider", side_effect=lambda pid: providers_map.get(pid)),
                mock.patch.object(bridge, "get_provider_key", return_value="stub_val"),
                mock.patch.dict(os.environ, env_patch),
                mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            ):
                # 1. Block mode -> HTTP 402
                budget.save_budget_config(
                    {
                        "schema_version": 1,
                        "daily_usd": None,
                        "default_task_usd": 1.0,
                        "action": "block",
                        "downgrade_providers": ["ollama"],
                        "tasks": {},
                    },
                    config_path=cfg_path,
                )
                h_blk = _MemHandler(
                    "/providers/deepseek/tasks/T-BLK/v1/messages",
                    {"Host": "127.0.0.1:58488", "x-api-key": tok},
                    {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
                )
                h_blk.do_POST()
                self.assertEqual(h_blk.status_code, 402)
                self.assertEqual(json.loads(h_blk.wfile.getvalue())["error"]["type"], "budget_exceeded")

                # 2. Downgrade mode -> rerouted to local ollama (HTTP 200, $0.00)
                budget.save_budget_config(
                    {
                        "schema_version": 1,
                        "daily_usd": None,
                        "default_task_usd": 0.5,
                        "action": "downgrade",
                        "downgrade_providers": ["ollama"],
                        "tasks": {},
                    },
                    config_path=cfg_path,
                )
                h_dg = _MemHandler(
                    "/providers/deepseek/tasks/T-DG/v1/messages",
                    {"Host": "127.0.0.1:58488", "x-api-key": tok},
                    {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
                )
                h_dg.do_POST()
                self.assertEqual(h_dg.status_code, 200)
                self.assertEqual(h_dg.response_headers.get("x-clhub-routed-provider"), "ollama")
                self.assertEqual(captured_urls[-1], "http://localhost:11434/v1/messages")
                self.assertEqual(json.loads(h_dg.wfile.getvalue())["content"][0]["text"], "DOWNGRADED_FREE_OK")

            blk_rows = ledger.UsageLedger(db_path=db_path).recent(limit=5, task_id="T-BLK")
            self.assertEqual(blk_rows[0]["status"], "budget_blocked")
            self.assertEqual(blk_rows[0]["http_status"], 402)

            dg_rows = ledger.UsageLedger(db_path=db_path).recent(limit=5, task_id="T-DG")
            self.assertEqual(dg_rows[0]["provider"], "ollama")
            self.assertEqual(dg_rows[0]["scenario"], "budget_downgrade")
            self.assertEqual(dg_rows[0]["cost_usd"], 0.0)

    def test_soft_threshold_warning_cli_and_response_header(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "budgets.json")
            db_path = os.path.join(td, "ledger.sqlite3")
            breaker_file = os.path.join(td, "breaker.json")
            tok = "local_tok_unit_softwarn_123456"

            lg = ledger.UsageLedger(db_path=db_path)
            lg.record(provider="deepseek", model="deepseek-chat", task_id="T-WARN", cost_usd=0.82)

            with mock.patch.dict(os.environ, {"CLHUB_BUDGET_FILE": cfg_path, "CLHUB_LEDGER_DB": db_path}):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = budget.main(["set", "--task", "T-WARN", "--limit", "1.0", "--warn-pct", "80", "--json"])
                self.assertEqual(rc, 0)
                st = json.loads(buf.getvalue())
                self.assertEqual(st["warn_pct"], 80.0)
                self.assertTrue(st["tasks"][0]["warning"])
                self.assertFalse(st["tasks"][0]["exceeded"])
                self.assertIn("WARN", budget.format_budget_status(st))

                dec = budget.evaluate_budget("deepseek", "T-WARN", ledger=lg, config_path=cfg_path)
                self.assertTrue(dec.allowed)
                self.assertFalse(dec.exceeded)
                self.assertTrue(dec.warning)
                self.assertAlmostEqual(dec.pct_used or 0.0, 82.0, places=1)

                ds_provider = {
                    "id": "deepseek",
                    "name": "DeepSeek",
                    "protocol": "anthropic",
                    "auth": "api",
                    "base_url": "https://upstream.example.test/anthropic",
                    "default_model": "deepseek-chat",
                    "models": ["deepseek-chat"],
                }
                ok_body = json.dumps({
                    "id": "msg_sw_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "deepseek-chat",
                    "content": [{"type": "text", "text": "SOFT_WARN_OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }).encode("utf-8")

                class _FakeOpener:
                    def open(self, req, timeout=120):
                        return _DummyResp(ok_body)

                with (
                    mock.patch.object(bridge, "is_client_disconnected", return_value=False),
                    mock.patch.object(bridge, "get_or_create_bridge_token", return_value=tok),
                    mock.patch.object(bridge, "get_provider", return_value=ds_provider),
                    mock.patch.object(bridge, "get_provider_key", return_value="stub_val"),
                    mock.patch.dict(os.environ, {"CLHUB_BREAKER_STATE_FILE": breaker_file}),
                    mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
                ):
                    h = _MemHandler(
                        "/providers/deepseek/tasks/T-WARN/v1/messages",
                        {"Host": "127.0.0.1:58488", "x-api-key": tok},
                        {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
                    )
                    h.do_POST()
                    self.assertEqual(h.status_code, 200)
                    warn_hdr = h.response_headers.get("x-clhub-budget-warning", "")
                    self.assertIn("soft_warn", warn_hdr)
                    self.assertIn("82.0%", warn_hdr)

                # Setting --warn-pct 0 disables soft warnings
                buf_off = io.StringIO()
                with mock.patch("sys.stdout", buf_off):
                    self.assertEqual(budget.main(["set", "--warn-pct", "0", "--json"]), 0)
                dec_off = budget.evaluate_budget("deepseek", "T-WARN", ledger=lg, config_path=cfg_path)
                self.assertTrue(dec_off.allowed)
                self.assertFalse(dec_off.warning)

    def test_worktree_and_provider_budget_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "budgets.json")
            db_path = os.path.join(td, "ledger.sqlite3")
            breaker_file = os.path.join(td, "breaker.json")
            tok = "local_tok_unit_wt_prov_123456"

            lg = ledger.UsageLedger(db_path=db_path)
            lg.record(provider="deepseek", model="deepseek-chat", task_id="T-A", worktree="feat-alpha", cost_usd=0.60)
            lg.record(provider="qwen", model="qwen-plus", task_id="T-B", worktree="feat-beta", cost_usd=0.85)

            with mock.patch.dict(os.environ, {"CLHUB_BUDGET_FILE": cfg_path, "CLHUB_LEDGER_DB": db_path}):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = budget.main([
                        "set", "--worktree", "feat-alpha", "--limit", "0.50", "--action", "block", "--json"
                    ])
                self.assertEqual(rc, 0)
                st = json.loads(buf.getvalue())
                self.assertEqual(len(st["worktrees"]), 1)
                self.assertTrue(st["worktrees"][0]["exceeded"])

                buf_p = io.StringIO()
                with mock.patch("sys.stdout", buf_p):
                    rc_p = budget.main([
                        "set", "--provider", "qwen", "--limit", "1.00", "--warn-pct", "80", "--json"
                    ])
                self.assertEqual(rc_p, 0)
                st_p = json.loads(buf_p.getvalue())
                self.assertEqual(len(st_p["providers"]), 1)
                self.assertTrue(st_p["providers"][0]["warning"])
                self.assertFalse(st_p["providers"][0]["exceeded"])
                rendered = budget.format_budget_status(st_p)
                self.assertIn("Per-Worktree Overrides:", rendered)
                self.assertIn("Per-Provider Caps (24h):", rendered)

                # Dry-run CLI check for worktree block & provider soft-warn
                chk_wt = io.StringIO()
                with mock.patch("sys.stdout", chk_wt):
                    rc_chk = budget.main(["check", "deepseek", "--worktree", "feat-alpha", "--json"])
                self.assertEqual(rc_chk, 1)
                dec_wt = json.loads(chk_wt.getvalue())
                self.assertEqual(dec_wt["scope"], "worktree")
                self.assertTrue(dec_wt["exceeded"])

                chk_pr = io.StringIO()
                with mock.patch("sys.stdout", chk_pr):
                    rc_pr = budget.main(["check", "qwen", "--task", "T-NEW", "--json"])
                self.assertEqual(rc_pr, 0)
                dec_pr = json.loads(chk_pr.getvalue())
                self.assertEqual(dec_pr["scope"], "provider")
                self.assertTrue(dec_pr["warning"])

                # End-to-end handler enforcement on worktree path attribution
                ds_provider = {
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
                    mock.patch.object(bridge, "get_or_create_bridge_token", return_value=tok),
                    mock.patch.object(bridge, "get_provider", return_value=ds_provider),
                    mock.patch.object(bridge, "get_provider_key", return_value="stub_val"),
                    mock.patch.dict(os.environ, {"CLHUB_BREAKER_STATE_FILE": breaker_file}),
                ):
                    h = _MemHandler(
                        "/providers/deepseek/tasks/T-FRESH/wt/feat-alpha/v1/messages",
                        {"Host": "127.0.0.1:58488", "x-api-key": tok},
                        {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
                    )
                    h.do_POST()
                    self.assertEqual(h.status_code, 402)
                    err_msg = json.loads(h.wfile.getvalue())["error"]["message"]
                    self.assertIn("Worktree 'feat-alpha'", err_msg)

                # Clear worktree & provider overrides cleanly
                buf_clr = io.StringIO()
                with mock.patch("sys.stdout", buf_clr):
                    rc_clr = budget.main(["clear", "--worktree", "feat-alpha", "--provider", "qwen", "--json"])
                self.assertEqual(rc_clr, 0)
                st_clr = json.loads(buf_clr.getvalue())
                self.assertFalse(st_clr["active"])

    def test_proactive_alerts_cooldown_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "alerts.json")
            st_path = os.path.join(td, "alert_state.json")
            with mock.patch.dict(os.environ, {"CLHUB_ALERTS_FILE": cfg_path, "CLHUB_ALERT_STATE_FILE": st_path}):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc = alerts.main(["set", "--macos-notify", "on", "--cooldown", "300", "--json"])
                self.assertEqual(rc, 0)
                st = json.loads(buf.getvalue())
                self.assertTrue(st["enabled"])
                self.assertTrue(st["macos_notify"])
                self.assertEqual(stat.S_IMODE(os.stat(cfg_path).st_mode), 0o600)

                with mock.patch("clhub_bridge.alerts._send_macos_notification", return_value=(True, "ok")) as m_mac:
                    r1 = alerts.emit_alert(
                        "budget_block", "clhub budget blocked", "Task T-1 exceeded limit",
                        severity="critical", provider="deepseek", task_id="T-1", scope="task",
                        sync=True, now=1000.0, config_path=cfg_path, state_path=st_path,
                    )
                    self.assertTrue(r1["dispatched"])
                    self.assertEqual(m_mac.call_count, 1)

                    r2 = alerts.emit_alert(
                        "budget_block", "clhub budget blocked", "Task T-1 exceeded limit",
                        severity="critical", provider="deepseek", task_id="T-1", scope="task",
                        sync=True, now=1100.0, config_path=cfg_path, state_path=st_path,
                    )
                    self.assertFalse(r2["dispatched"])
                    self.assertEqual(r2["reason"], "cooldown")

                    r3 = alerts.emit_alert(
                        "budget_block", "clhub budget blocked", "Task T-1 exceeded limit",
                        severity="critical", provider="deepseek", task_id="T-1", scope="task",
                        sync=True, now=1350.0, config_path=cfg_path, state_path=st_path,
                    )
                    self.assertTrue(r3["dispatched"])
                    self.assertEqual(m_mac.call_count, 2)
                    self.assertEqual(len(alerts.read_alert_history(limit=10, state_path=st_path)), 2)

                buf_clr = io.StringIO()
                with mock.patch("sys.stdout", buf_clr):
                    self.assertEqual(alerts.main(["clear", "--json"]), 0)
                self.assertFalse(json.loads(buf_clr.getvalue())["enabled"])


if __name__ == "__main__":
    unittest.main()

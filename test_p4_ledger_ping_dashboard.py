"""Offline unit tests for Phase 4 features:
- P4-A: Prompt cache savings, ledger stats, and prune_events (--dry-run / --vacuum)
- P4-B: Zero-token provider probe (`clhub ping`) with mocked HTTP probe
- P4-C: Dashboard read-only routing, custom pricing, alerts & cache savings
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from clhub_bridge.dashboard import collect_dashboard_payload, render_dashboard_html
from clhub_bridge.ledger import (
    UsageLedger,
    estimate_cache_savings_usd,
    format_markdown_report,
    format_stats,
    format_summary,
)
from clhub_bridge.ping import format_ping_results, ping_providers


class TestP4LedgerGovernance(unittest.TestCase):
    def test_cache_savings_estimation(self) -> None:
        # deepseek-chat: input=$0.27/M, cache_read=$0.07/M -> saves $0.20 per 1M cached tokens
        saved = estimate_cache_savings_usd(
            provider="deepseek",
            model="deepseek-chat",
            cache_read_tokens=1_000_000,
        )
        self.assertAlmostEqual(saved, 0.20, places=5)

        # Zero-cost providers (ollama/agy) report 0.0 savings
        self.assertEqual(
            estimate_cache_savings_usd(provider="ollama", model="qwen3:32b", cache_read_tokens=500_000),
            0.0,
        )
        self.assertEqual(
            estimate_cache_savings_usd(provider="agy", model="deepseek-chat", cache_read_tokens=500_000),
            0.0,
        )

    def test_summary_stats_and_prune_events(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clhub-p4-ledger-") as tmp:
            db_path = os.path.join(tmp, "usage.db")
            lg = UsageLedger(db_path=db_path)
            now = 1_800_000_000.0
            old_ts = now - 45 * 86400.0
            recent_ts = now - 3600.0

            lg.record(
                ts=old_ts,
                provider="deepseek",
                model="deepseek-chat",
                ingress="anthropic",
                input_tokens=100_000,
                output_tokens=10_000,
                cache_read_tokens=50_000,
                latency_ms=200,
                status="ok",
                task_id="OLD-TASK",
            )
            lg.record(
                ts=recent_ts,
                provider="deepseek",
                model="deepseek-chat",
                ingress="anthropic",
                input_tokens=200_000,
                output_tokens=20_000,
                cache_read_tokens=1_000_000,
                latency_ms=150,
                status="ok",
                task_id="NEW-TASK",
            )

            summary = lg.summary(since_seconds=None)
            self.assertGreater(summary["totals"]["cache_savings_usd"], 0.0)
            self.assertIn("cache_saved=$", format_summary(summary))
            self.assertIn("Prompt Cache Savings", format_markdown_report(summary))

            st = lg.stats()
            self.assertEqual(st["total_events"], 2)
            self.assertGreater(st["total_size_bytes"], 0)
            self.assertEqual(st["distinct_providers"], 1)
            self.assertIn("CLHUB LEDGER DATABASE STATS", format_stats(st))

            # Dry run must not delete
            dry = lg.prune_events(older_than_seconds=30 * 86400.0, dry_run=True, now=now)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["would_delete"], 1)
            self.assertEqual(dry["deleted"], 0)
            self.assertEqual(lg.stats()["total_events"], 2)

            # Real prune with vacuum deletes old row and preserves recent row
            pruned = lg.prune_events(older_than_seconds=30 * 86400.0, dry_run=False, vacuum=True, now=now)
            self.assertFalse(pruned["dry_run"])
            self.assertTrue(pruned["vacuumed"])
            self.assertEqual(pruned["deleted"], 1)
            self.assertEqual(pruned["remaining"], 1)
            self.assertEqual(lg.stats()["total_events"], 1)


class TestP4PingProber(unittest.TestCase):
    def test_ping_providers_offline_statuses_and_secret_safety(self) -> None:
        secret_key = "sk-super-secret-ping-token-99999"
        with tempfile.TemporaryDirectory(prefix="clhub-p4-ping-") as tmp:
            keys_dir = Path(tmp) / "keys"
            keys_dir.mkdir()
            (keys_dir / "deepseek").write_text(secret_key, encoding="utf-8")
            (keys_dir / "zai").write_text("sk-zai-test-key", encoding="utf-8")
            (keys_dir / "kimi").write_text("sk-kimi-test-key", encoding="utf-8")
            (keys_dir / "qwen").write_text("sk-qwen-test-key", encoding="utf-8")

            providers_doc = {
                "providers": [
                    {"id": "agy", "name": "AGY", "alias": "clagy", "protocol": "local-process", "auth": "subscription"},
                    {"id": "ollama", "name": "Ollama", "alias": "clol", "protocol": "openai-chat", "auth": "local", "base_url": "http://127.0.0.1:11434"},
                    {"id": "deepseek", "name": "DeepSeek", "alias": "clds", "protocol": "openai-chat", "auth": "api", "base_url": "https://api.deepseek.com/v1"},
                    {"id": "zai", "name": "Z.AI", "alias": "clza", "protocol": "anthropic", "auth": "api", "base_url": "https://api.z.ai/api/anthropic"},
                    {"id": "kimi", "name": "Kimi", "alias": "clki", "protocol": "openai-chat", "auth": "api", "base_url": "https://api.moonshot.ai/v1"},
                    {"id": "qwen", "name": "Qwen", "alias": "clqw", "protocol": "openai-chat", "auth": "api", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
                    {"id": "grok", "name": "Grok", "alias": "clgr", "protocol": "openai-chat", "auth": "api", "base_url": "https://api.x.ai/v1", "key_env": "XAI_API_KEY"},
                ]
            }
            providers_file = Path(tmp) / "providers.json"
            providers_file.write_text(json.dumps(providers_doc), encoding="utf-8")

            def fake_probe(url: str, *, headers=None, timeout=5.0, bypass_proxy=False):
                if "/health" in url:
                    return 200, b'{"mode":"full_bridge","version":"0.12.0"}', None, 3
                if "/api/tags" in url:
                    return 200, b'{"models":[{"name":"qwen3"}]}', None, 5
                if "deepseek" in url:
                    return 200, b'{"data":[]}', None, 42
                if "api.z.ai" in url:
                    return 404, None, "Not Found", 55
                if "moonshot" in url:
                    return 401, None, "Unauthorized", 31
                if "dashscope" in url:
                    return 429, None, "Too Many Requests", 29
                return 0, None, "connection refused", 10

            # Clear XAI_API_KEY if set in env
            old_xai = os.environ.pop("XAI_API_KEY", None)
            try:
                res = ping_providers(
                    "all",
                    providers_path=str(providers_file),
                    keys_dir=str(keys_dir),
                    legacy_keys_dir=str(Path(tmp) / "no_legacy"),
                    http_probe_fn=fake_probe,
                )
            finally:
                if old_xai is not None:
                    os.environ["XAI_API_KEY"] = old_xai

            by_id = {r["id"]: r for r in res["results"]}
            self.assertEqual(by_id["agy"]["status"], "OK")
            self.assertIn("full_bridge", by_id["agy"]["detail"])
            self.assertEqual(by_id["ollama"]["status"], "OK")
            self.assertIn("1 local model", by_id["ollama"]["detail"])
            self.assertEqual(by_id["deepseek"]["status"], "OK")
            self.assertEqual(by_id["zai"]["status"], "OK")  # Anthropic 404 on /v1/models treated as reachable
            self.assertEqual(by_id["kimi"]["status"], "AUTH_ERROR")
            self.assertEqual(by_id["qwen"]["status"], "RATE_LIMITED")
            self.assertEqual(by_id["grok"]["status"], "UNCONFIGURED")

            # Verify API key never leaks into JSON or formatted output
            serialized = json.dumps(res)
            rendered = format_ping_results(res)
            self.assertNotIn(secret_key, serialized)
            self.assertNotIn(secret_key, rendered)
            self.assertIn("CLHUB PROVIDER CONNECTIVITY", rendered)


class TestP4DashboardIntegration(unittest.TestCase):
    def test_dashboard_payload_and_html_include_p4_sections(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clhub-p4-dash-") as tmp:
            lg = UsageLedger(db_path=os.path.join(tmp, "usage.db"))
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                ingress="anthropic",
                input_tokens=100_000,
                output_tokens=5_000,
                cache_read_tokens=500_000,
                latency_ms=120,
                status="ok",
            )

            payload = collect_dashboard_payload(
                window="7d",
                ledger=lg,
                routing={
                    "enabled": True,
                    "config_exists": True,
                    "longContextThreshold": 80000,
                    "longContextHysteresisFloor": 64000,
                    "scenarios": {
                        "background": {"effective": "deepseek,deepseek-chat", "source": "config", "parsed": {}},
                    },
                },
                pricing={
                    "pricing_file_exists": True,
                    "custom_count": 1,
                    "builtin_count": 12,
                    "zero_cost_providers": ["agy", "ollama"],
                    "models": [
                        {"model": "my-custom-model", "source": "custom", "input": 1.0, "cache_read": 0.1, "cache_creation": 1.25, "output": 4.0, "overrides_builtin": False}
                    ],
                },
                alerts={
                    "enabled": True,
                    "cooldown_seconds": 300,
                    "macos_notify": True,
                    "webhook_configured": True,
                    "webhook_preview": "https://hooks.example.com/...",
                    "events": {"budget_warn": True},
                    "recent_count": 1,
                    "recent": [
                        {"ts": time.time(), "event": "budget_warn", "severity": "warn", "title": "80% daily budget", "message": "Spend warning"}
                    ],
                },
            )

            self.assertIn("routing", payload)
            self.assertIn("pricing", payload)
            self.assertIn("alerts", payload)
            self.assertTrue(payload["routing"]["enabled"])
            self.assertEqual(payload["pricing"]["custom_count"], 1)
            self.assertEqual(payload["alerts"]["webhook_preview"], "https://hooks.example.com/...")
            self.assertGreater(payload["ledger"]["totals"]["cache_savings_usd"], 0.0)

            html = render_dashboard_html()
            for marker in (
                "routing-body",
                "pricing-body",
                "alerts-body",
                "renderRoutingPricing",
                "renderAlerts",
                "cache_savings_usd",
                "lang-btn",
                "clhub_dash_lang",
                "applyLang",
                "本地 AI 内核",
            ):
                self.assertIn(marker, html)
            self.assertNotIn('"No events matching "{q}"', html)
            self.assertIn("str.split(", html)


if __name__ == "__main__":
    unittest.main()

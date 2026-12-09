"""Unit tests for P2 dashboard SVG trend series and P3 clhub pricing / clhub route CLIs."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import time
import unittest
from unittest import mock

from clhub_bridge import dashboard, ledger, pricing, router


class TestTrendSeriesAndDashboard(unittest.TestCase):
    def test_trend_series_hourly_and_daily(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ledger.sqlite3")
            lg = ledger.UsageLedger(db_path=db_path)
            now = 1_765_000_000.0  # fixed deterministic timestamp
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                input_tokens=100_000,
                output_tokens=10_000,
                cost_usd=0.038,
                ts=now - 3600,
            )
            lg.record(
                provider="deepseek",
                model="deepseek-chat",
                input_tokens=200_000,
                output_tokens=20_000,
                cost_usd=0.076,
                ts=now - 120,
            )

            tr_24h = lg.trend_series(since_seconds=86400.0, window="24h", now=now)
            self.assertEqual(tr_24h["granularity"], "hour")
            self.assertGreaterEqual(len(tr_24h["points"]), 24)
            self.assertEqual(tr_24h["total_requests"], 2)
            self.assertAlmostEqual(tr_24h["total_cost_usd"], 0.114, places=5)
            self.assertAlmostEqual(tr_24h["max_cost_usd"], 0.076, places=5)
            self.assertEqual(tr_24h["max_requests"], 1)

            tr_7d = lg.trend_series(since_seconds=7 * 86400.0, window="7d", now=now)
            self.assertEqual(tr_7d["granularity"], "day")
            self.assertGreaterEqual(len(tr_7d["points"]), 7)
            self.assertEqual(tr_7d["total_requests"], 2)
            self.assertAlmostEqual(tr_7d["total_cost_usd"], 0.114, places=5)

    def test_dashboard_payload_and_svg_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ledger.sqlite3")
            lg = ledger.UsageLedger(db_path=db_path)
            lg.record(provider="deepseek", model="deepseek-chat", input_tokens=50_000, output_tokens=5_000)

            payload = dashboard.collect_dashboard_payload(window="24h", ledger=lg)
            self.assertIn("trend", payload)
            self.assertEqual(payload["trend"]["granularity"], "hour")
            self.assertEqual(payload["trend"]["total_requests"], 1)

            html = dashboard.render_dashboard_html()
            self.assertIn("trend-metric-seg", html)
            self.assertIn("renderTrend", html)
            self.assertIn("createElementNS", html)


class TestPricingCLI(unittest.TestCase):
    def test_pricing_set_show_estimate_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = os.path.join(tmp, "pricing.json")
            with mock.patch.dict(os.environ, {"CLHUB_PRICING_FILE": pfile}):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = pricing.main(["set", "custom-pro", "--input", "2.0", "--output", "8.0", "--json"])
                self.assertEqual(rc, 0)
                set_res = json.loads(buf.getvalue())
                self.assertEqual(set_res["model"], "custom-pro")
                self.assertAlmostEqual(set_res["rates_per_1m_usd"]["cache_read"], 0.5, places=6)
                self.assertAlmostEqual(set_res["rates_per_1m_usd"]["cache_creation"], 2.0, places=6)

                mode = stat.S_IMODE(os.stat(pfile).st_mode)
                self.assertEqual(mode, 0o600)

                # Ledger cost estimation must pick up the custom rate
                cost = ledger.estimate_cost_usd(
                    "deepseek",
                    "custom-pro",
                    input_tokens=500_000,
                    output_tokens=250_000,
                    pricing_path=pfile,
                )
                self.assertAlmostEqual(cost, 3.0, places=6)

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = pricing.main(["show", "--custom-only", "--json"])
                self.assertEqual(rc, 0)
                show_res = json.loads(buf.getvalue())
                self.assertEqual(show_res["custom_count"], 1)
                self.assertEqual(show_res["models"][0]["model"], "custom-pro")

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = pricing.main(["reset", "custom-pro", "--json"])
                self.assertEqual(rc, 0)
                rst_res = json.loads(buf.getvalue())
                self.assertEqual(rst_res["removed"], ["custom-pro"])

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = pricing.main(["show", "--custom-only", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue())["custom_count"], 0)


class TestRouteCLI(unittest.TestCase):
    def test_route_set_show_dry_run_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rfile = os.path.join(tmp, "router.json")
            env_patch = {
                "CLHUB_ROUTER_CONFIG": rfile,
                "CLHUB_SMART_ROUTING": "1",
                "DEEPSEEK_API_KEY": "test-placeholder-value",
            }
            with mock.patch.dict(os.environ, env_patch):
                for k in (
                    "CLHUB_BACKGROUND_ROUTE",
                    "CLHUB_IMAGE_ROUTE",
                    "CLHUB_LONG_CONTEXT_ROUTE",
                    "CLHUB_WEBSEARCH_ROUTE",
                    "CLHUB_THINK_ROUTE",
                    "CLHUB_LONG_CONTEXT_THRESHOLD",
                ):
                    os.environ.pop(k, None)

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = router.main(
                        [
                            "set",
                            "--background",
                            "deepseek,deepseek-chat",
                            "--think",
                            "deepseek,deepseek-reasoner",
                            "--long-threshold",
                            "120000",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                st = json.loads(buf.getvalue())
                self.assertTrue(st["enabled"])
                self.assertEqual(st["longContextThreshold"], 120000)
                self.assertEqual(st["scenarios"]["think"]["effective"], "deepseek,deepseek-reasoner")
                self.assertEqual(stat.S_IMODE(os.stat(rfile).st_mode), 0o600)

                # Dry-run: think scenario routes to deepseek-reasoner
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = router.main(["dry-run", "--provider", "agy", "--model", "claude-sonnet-4-6", "--think", "--json"])
                self.assertEqual(rc, 0)
                dr = json.loads(buf.getvalue())
                self.assertEqual(dr["scenario"], "think")
                self.assertEqual(dr["target_provider"], "deepseek")
                self.assertEqual(dr["target_model"], "deepseek-reasoner")
                self.assertTrue(dr["overridden"])

                # Dry-run: multimodal intercepts BEFORE background (never routes to deepseek)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = router.main(
                        ["dry-run", "--provider", "agy", "--model", "claude-haiku-4-5", "--multimodal", "--json"]
                    )
                self.assertEqual(rc, 0)
                dr_mm = json.loads(buf.getvalue())
                self.assertEqual(dr_mm["scenario"], "image")
                self.assertEqual(dr_mm["target_provider"], "agy")

                # Clear think scenario
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = router.main(["clear", "think", "--json"])
                self.assertEqual(rc, 0)
                st2 = json.loads(buf.getvalue())
                self.assertIsNone(st2["scenarios"]["think"]["effective"])


if __name__ == "__main__":
    unittest.main()

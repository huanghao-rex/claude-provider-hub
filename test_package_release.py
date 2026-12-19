"""Unit and isolated smoke tests for package_release.py."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

import package_release

ROOT = Path(__file__).resolve().parent


class TestPackageRelease(unittest.TestCase):
    def test_validate_release_inputs_detects_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_repo = Path(tmp)
            shutil.copyfile(ROOT / "compatibility.json", tmp_repo / "compatibility.json")
            shutil.copyfile(ROOT / "providers.json", tmp_repo / "providers.json")
            (tmp_repo / "VERSION").write_text("9.9.9\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                package_release.validate_release_inputs(tmp_repo)
            self.assertIn("Version mismatch", str(ctx.exception))

    def test_check_archive_members_rejects_forbidden_files(self) -> None:
        expected = sorted(package_release.RELEASE_FILES)
        top = "clhub-v0.5.0"
        members_with_log = [f"{top}/{rel}" for rel in expected] + [f"{top}/bridge_debug.log"]
        with self.assertRaises(RuntimeError):
            package_release._check_archive_members(members_with_log, top, expected)

        members_with_git = [f"{top}/{rel}" for rel in expected] + [f"{top}/.git/HEAD"]
        with self.assertRaises(RuntimeError):
            package_release._check_archive_members(members_with_git, top, expected)

    def test_build_and_verify_release_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "release-out"
            summary = package_release.build_release(repo_dir=ROOT, output_dir=out_dir)
            version = summary["version"]

            self.assertEqual(version, (ROOT / "VERSION").read_text(encoding="utf-8").strip())
            self.assertTrue((out_dir / f"clhub-v{version}.tar.gz").is_file())
            self.assertTrue((out_dir / f"clhub-v{version}.zip").is_file())
            self.assertTrue((out_dir / f"clhub-sidecar-v{version}.tar.gz").is_file())
            self.assertTrue((out_dir / "compatibility.json").is_file())
            self.assertTrue((out_dir / "SHA256SUMS").is_file())
            self.assertTrue((out_dir / "release-manifest.json").is_file())

            meta = json.loads((out_dir / "release-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["file_count"], len(package_release.RELEASE_FILES))
            self.assertEqual(meta["sidecar_file_count"], len(package_release.SIDECAR_FILES))
            self.assertNotIn("bridge.py", meta["sidecar_files"])
            self.assertIn("sidecar_server.py", meta["sidecar_files"])

            checks = package_release.verify_release(output_dir=out_dir, version=version)
            self.assertTrue(any("SHA256SUMS verified" in c for c in checks))
            self.assertTrue(any("test_governance_boundaries.py" in c for c in checks))
            self.assertTrue(any("sidecar_server.py --self-check" in c for c in checks))

    def test_sidecar_server_readonly_http_contract(self) -> None:
        import threading
        import types
        import urllib.error
        import urllib.request
        import sidecar_server

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            snap_file = state_dir / "usage-snapshot.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "source": "test",
                        "preferred": "account2",
                        "accounts": {
                            "account2": {
                                "preferred": True,
                                "status": "ok",
                                "fetched_at": 1765280000,
                                "buckets": {
                                    "gemini-weekly": {
                                        "group": "Gemini Models",
                                        "window": "weekly",
                                        "remaining_fraction": 0.64,
                                        "disabled": False,
                                    }
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ledger_missing = state_dir / "missing-ledger.sqlite3"

            # 1. Always verify snapshot assembly contract in-process
            direct_snap = sidecar_server.collect_hud_snapshot(
                version="0.8.0",
                state_dir=state_dir,
                ledger_path=ledger_missing,
            )
            self.assertEqual(direct_snap["schema_version"], 2)
            self.assertEqual(direct_snap["kernel"]["mode"], "readonly_sidecar")
            self.assertEqual(direct_snap["providers"][0]["id"], "agy")
            self.assertEqual(direct_snap["providers"][0]["status"], "LIVE")
            self.assertEqual(direct_snap["providers"][0]["windows"][0]["remaining_percent"], 64.0)

            # 2. Verify HTTP handler contract over loopback (or in-process fallback if sandbox blocks bind)
            try:
                server = sidecar_server.SidecarHTTPServer(
                    ("127.0.0.1", 0),
                    sidecar_server.SidecarRequestHandler,
                    version="0.8.0",
                    token="testtok",
                    state_dir=state_dir,
                    ledger_path=ledger_missing,
                )
            except PermissionError:
                def _invoke_handler(method: str, path: str) -> tuple[int, dict]:
                    handler = sidecar_server.SidecarRequestHandler.__new__(sidecar_server.SidecarRequestHandler)
                    handler.path = path
                    handler.headers = {"Host": "127.0.0.1:18442"}
                    handler.server = types.SimpleNamespace(
                        sidecar_version="0.8.0",
                        sidecar_token="testtok",
                        state_dir=state_dir,
                        ledger_path=ledger_missing,
                        stop_event=threading.Event(),
                    )
                    captured: dict[str, object] = {}

                    def _capture_json(status: int, payload: dict) -> None:
                        captured["status"] = status
                        captured["payload"] = payload

                    handler._send_json = _capture_json  # type: ignore[method-assign]
                    getattr(handler, f"do_{method}")()
                    return int(captured["status"]), dict(captured["payload"])  # type: ignore[arg-type]

                st_h, health = _invoke_handler("GET", "/health")
                self.assertEqual(st_h, 200)
                self.assertEqual(health["status"], "clhub_sidecar")
                self.assertEqual(health["mode"], "readonly_sidecar")
                self.assertEqual(health["schema_version"], 2)

                st_s, snap = _invoke_handler("GET", "/v1/hud/snapshot")
                self.assertEqual(st_s, 200)
                self.assertEqual(snap["providers"][0]["windows"][0]["remaining_percent"], 64.0)

                st_p, err = _invoke_handler("POST", "/v1/control/refresh")
                self.assertEqual(st_p, 405)
                self.assertEqual(err["error"], "readonly_sidecar")
                return

            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "clhub_sidecar")
                self.assertEqual(health["mode"], "readonly_sidecar")
                self.assertEqual(health["schema_version"], 2)

                with opener.open(f"http://127.0.0.1:{port}/v1/hud/snapshot", timeout=3) as resp:
                    snap = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(snap["schema_version"], 2)
                self.assertEqual(snap["kernel"]["mode"], "readonly_sidecar")
                self.assertEqual(snap["providers"][0]["id"], "agy")
                self.assertEqual(snap["providers"][0]["status"], "LIVE")
                self.assertEqual(snap["providers"][0]["windows"][0]["remaining_percent"], 64.0)

                post_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/control/refresh",
                    data=b"{}",
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(post_req, timeout=3)
                self.assertEqual(ctx.exception.code, 405)
            finally:
                server.stop_event.set()
                server.shutdown()
                server.server_close()
                t.join(timeout=2)

    def test_full_bridge_health_and_hud_snapshot_schema_v2(self) -> None:
        import io
        import os
        import types
        import bridge
        from clhub_bridge.breaker import CircuitBreaker, ErrorKind

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            quota_file = state_dir / "quota.json"
            snap_file = state_dir / "usage-snapshot.json"
            breaker_file = state_dir / "breaker.json"
            budget_file = state_dir / "budgets.json"
            ledger_file = state_dir / "ledger.sqlite3"

            snap_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "source": "bridge-test",
                        "preferred": "default",
                        "accounts": {
                            "default": {
                                "preferred": True,
                                "status": "ok",
                                "fetched_at": 1765280123,
                                "buckets": {
                                    "gemini-5h": {
                                        "group": "Gemini Models",
                                        "window": "5h",
                                        "remaining_fraction": 0.75,
                                        "disabled": False,
                                    }
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            budget_file.write_text(
                json.dumps({"daily_usd": 12.5, "warn_pct": 85.4, "action": "downgrade"}),
                encoding="utf-8",
            )
            cb = CircuitBreaker(state_path=str(breaker_file))
            cb.record_failure("deepseek", ErrorKind.QUOTA_EXHAUSTED, retry_after=300, reason="quota")

            env_keys = (
                "CLHUB_AGY_STATE_FILE",
                "CLHUB_AGY_SNAPSHOT_FILE",
                "CLHUB_BREAKER_STATE_FILE",
                "CLHUB_BUDGET_FILE",
                "CLHUB_LEDGER_DB",
            )
            old_env = {k: os.environ.get(k) for k in env_keys}
            os.environ["CLHUB_AGY_STATE_FILE"] = str(quota_file)
            os.environ["CLHUB_AGY_SNAPSHOT_FILE"] = str(snap_file)
            os.environ["CLHUB_BREAKER_STATE_FILE"] = str(breaker_file)
            os.environ["CLHUB_BUDGET_FILE"] = str(budget_file)
            os.environ["CLHUB_LEDGER_DB"] = str(ledger_file)
            try:
                def _invoke_bridge_get(path: str) -> tuple[int, dict]:
                    handler = bridge.ClagyHandler.__new__(bridge.ClagyHandler)
                    handler.path = path
                    handler.headers = {"Host": f"127.0.0.1:{bridge.DEFAULT_PORT}"}
                    handler.server = types.SimpleNamespace(active_requests=3)
                    handler.wfile = io.BytesIO()
                    captured: dict[str, object] = {"status": 0, "headers": {}}

                    def _send_response(code: int, _msg=None) -> None:
                        captured["status"] = code

                    def _send_header(k: str, v: str) -> None:
                        captured["headers"][k.lower()] = v  # type: ignore[index]

                    handler.send_response = _send_response  # type: ignore[method-assign]
                    handler.send_header = _send_header  # type: ignore[method-assign]
                    handler.end_headers = lambda: None  # type: ignore[method-assign]
                    handler.do_GET()
                    return int(captured["status"]), json.loads(handler.wfile.getvalue().decode("utf-8"))

                st_h, health = _invoke_bridge_get("/health")
                self.assertEqual(st_h, 200)
                self.assertEqual(health["status"], "clhub")
                self.assertEqual(health["mode"], "full_bridge")
                self.assertEqual(health["schema_version"], 2)
                self.assertIn("control_mutations", health["capabilities"])
                self.assertEqual(health["version"], (ROOT / "VERSION").read_text(encoding="utf-8").strip())
                self.assertEqual(health["active_requests"], 3)

                st_s, snap = _invoke_bridge_get("/v1/hud/snapshot")
                self.assertEqual(st_s, 200)
                self.assertEqual(snap["schema_version"], 2)
                self.assertEqual(snap["kernel"]["mode"], "full_bridge")
                self.assertEqual(snap["kernel"]["active_requests"], 3)
                self.assertIn("control_mutations", snap["kernel"]["capabilities"])
                self.assertEqual(snap["providers"][0]["id"], "agy")
                self.assertEqual(snap["providers"][0]["windows"][0]["remaining_percent"], 75.0)
                self.assertTrue(snap["budget"]["active"])
                self.assertEqual(snap["budget"]["daily_usd"], 12.5)
                self.assertIsInstance(snap["budget"]["warn_pct"], int)
                self.assertEqual(snap["budget"]["warn_pct"], 85)
                self.assertEqual(snap["breakers"]["open_count"], 1)
                self.assertEqual(snap["breakers"]["open_providers"], ["deepseek"])
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_full_bridge_control_mutations_contract(self) -> None:
        import io
        import os
        import types
        import bridge
        from clhub_bridge.breaker import CircuitBreaker, ErrorKind

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            token_file = state_dir / "bridge_token"
            pref_file = state_dir / "preferred_account"
            accts_dir = state_dir / "agy_accounts"
            (accts_dir / "account2" / ".gemini" / "antigravity-cli").mkdir(parents=True)
            quota_file = state_dir / "quota.json"
            snap_file = state_dir / "usage-snapshot.json"
            breaker_file = state_dir / "breaker.json"
            budget_file = state_dir / "budgets.json"
            ledger_file = state_dir / "ledger.sqlite3"

            cb = CircuitBreaker(state_path=str(breaker_file))
            cb.record_failure("deepseek", ErrorKind.QUOTA_EXHAUSTED, retry_after=300, reason="quota")
            cb.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, retry_after=120, reason="429")

            env_keys = (
                "CLHUB_AGY_PREFERRED_FILE",
                "CLHUB_AGY_ACCOUNTS_DIR",
                "CLHUB_AGY_STATE_FILE",
                "CLHUB_AGY_SNAPSHOT_FILE",
                "CLHUB_BREAKER_STATE_FILE",
                "CLHUB_BUDGET_FILE",
                "CLHUB_LEDGER_DB",
            )
            old_env = {k: os.environ.get(k) for k in env_keys}
            old_token_file = bridge.TOKEN_FILE
            bridge.TOKEN_FILE = str(token_file)
            os.environ["CLHUB_AGY_PREFERRED_FILE"] = str(pref_file)
            os.environ["CLHUB_AGY_ACCOUNTS_DIR"] = str(accts_dir)
            os.environ["CLHUB_AGY_STATE_FILE"] = str(quota_file)
            os.environ["CLHUB_AGY_SNAPSHOT_FILE"] = str(snap_file)
            os.environ["CLHUB_BREAKER_STATE_FILE"] = str(breaker_file)
            os.environ["CLHUB_BUDGET_FILE"] = str(budget_file)
            os.environ["CLHUB_LEDGER_DB"] = str(ledger_file)
            try:
                tok = bridge.get_or_create_bridge_token()

                def _invoke_post(path: str, payload: dict | None = None, *, token: str | None = tok, header: str = "Authorization") -> tuple[int, dict]:
                    raw = b"" if payload is None else json.dumps(payload).encode("utf-8")
                    headers = {
                        "Host": f"127.0.0.1:{bridge.DEFAULT_PORT}",
                        "Content-Length": str(len(raw)),
                        "Content-Type": "application/json",
                    }
                    if token is not None:
                        headers[header] = f"Bearer {token}" if header == "Authorization" else token
                    handler = bridge.ClagyHandler.__new__(bridge.ClagyHandler)
                    handler.path = path
                    handler.headers = headers
                    handler.server = types.SimpleNamespace(active_requests=0)
                    handler.rfile = io.BytesIO(raw)
                    handler.wfile = io.BytesIO()
                    captured: dict[str, object] = {"status": 0}

                    def _send_response(code: int, _msg=None) -> None:
                        captured["status"] = code

                    handler.send_response = _send_response  # type: ignore[method-assign]
                    handler.send_header = lambda _k, _v: None  # type: ignore[method-assign]
                    handler.end_headers = lambda: None  # type: ignore[method-assign]
                    handler.do_POST()
                    return int(captured["status"]), json.loads(handler.wfile.getvalue().decode("utf-8"))

                # 1. Missing or wrong token must be rejected with 401.
                st_unauth, _ = _invoke_post("/v1/control/refresh", {"force": False}, token=None)
                self.assertEqual(st_unauth, 401)
                st_badtok, _ = _invoke_post("/v1/control/refresh", {"force": False}, token="wrong_tok")
                self.assertEqual(st_badtok, 401)

                # 2. AGY prefer validation & atomic persistence (also reflected immediately in returned snapshot).
                snap_file.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "source": "bridge-test",
                            "preferred": "default",
                            "accounts": {
                                "default": {
                                    "preferred": True,
                                    "status": "ok",
                                    "fetched_at": 1765280123,
                                    "buckets": {
                                        "gemini-5h": {
                                            "group": "Gemini Models",
                                            "window": "5h",
                                            "remaining_fraction": 0.40,
                                            "disabled": False,
                                        }
                                    },
                                },
                                "account2": {
                                    "preferred": False,
                                    "status": "ok",
                                    "fetched_at": 1765280123,
                                    "buckets": {
                                        "gemini-5h": {
                                            "group": "Gemini Models",
                                            "window": "5h",
                                            "remaining_fraction": 0.90,
                                            "disabled": False,
                                        }
                                    },
                                },
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                st_bad_id, _ = _invoke_post("/v1/control/agy/prefer", {"account_id": "../escape"})
                self.assertEqual(st_bad_id, 400)
                st_missing, _ = _invoke_post("/v1/control/agy/prefer", {"account_id": "ghost"})
                self.assertEqual(st_missing, 404)
                st_ok, res_pref = _invoke_post(
                    "/v1/control/agy/prefer", {"account_id": "account2"}, header="X-Clhub-Token"
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(res_pref["ok"])
                self.assertEqual(res_pref["action"], "agy_prefer")
                self.assertEqual(res_pref["account_id"], "account2")
                self.assertEqual(pref_file.read_text(encoding="utf-8").strip(), "account2")
                self.assertEqual(res_pref["snapshot"]["schema_version"], 2)
                agy_snap = res_pref["snapshot"]["providers"][0]
                self.assertEqual(agy_snap["agy"]["active_account"], "account2")
                self.assertEqual(agy_snap["windows"][0]["remaining_percent"], 90.0)
                active_ids = [a["id"] for a in agy_snap["agy"]["accounts"] if a["is_active"]]
                self.assertEqual(active_ids, ["account2"])

                # 3. Breaker reset (single provider then all).
                st_b1, res_b1 = _invoke_post("/v1/control/breaker/reset", {"provider": "deepseek"})
                self.assertEqual(st_b1, 200)
                self.assertEqual(res_b1["cleared_providers"], ["deepseek"])
                self.assertEqual(res_b1["snapshot"]["breakers"]["open_count"], 1)
                self.assertEqual(res_b1["snapshot"]["breakers"]["open_providers"], ["gemini"])

                st_b2, res_b2 = _invoke_post("/v1/control/breaker/reset", {"provider": "all"})
                self.assertEqual(st_b2, 200)
                self.assertEqual(res_b2["cleared_providers"], ["gemini"])
                self.assertEqual(res_b2["snapshot"]["breakers"]["open_count"], 0)

                # 4. Refresh endpoint returns fresh Schema v2 snapshot and counts bucket-bearing probes.
                st_ref, res_ref = _invoke_post("/v1/control/refresh", {"force": False})
                self.assertEqual(st_ref, 200)
                self.assertTrue(res_ref["ok"])
                self.assertEqual(res_ref["action"], "refresh")
                self.assertEqual(res_ref["snapshot"]["kernel"]["mode"], "full_bridge")

                old_probe = bridge.get_cached_or_probe_usage
                old_agy_bin = bridge.AGY_BIN
                fake_bin = state_dir / "fake-agy"
                fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                bridge.AGY_BIN = str(fake_bin)
                bridge.get_cached_or_probe_usage = lambda aid, *_a, **_kw: {
                    "fetched_at": 1765280999.0,
                    "buckets": {"gemini-5h": {"remaining_fraction": 0.8}},
                }
                try:
                    st_ref2, res_ref2 = _invoke_post("/v1/control/refresh", {"force": True})
                finally:
                    bridge.get_cached_or_probe_usage = old_probe
                    bridge.AGY_BIN = old_agy_bin
                self.assertEqual(st_ref2, 200)
                self.assertEqual(sorted(res_ref2["refreshed_accounts"]), ["account2", "default"])

                # 5. Per-provider 24h budget control (USD, CNY conversion, zero-cost rejection, and clear).
                st_b_unauth, _ = _invoke_post("/v1/control/budget/set", {"provider": "qwen", "limit_usd": 5.0}, token=None)
                self.assertEqual(st_b_unauth, 401)
                st_b_zero, _ = _invoke_post("/v1/control/budget/set", {"provider": "agy", "limit_usd": 5.0})
                self.assertEqual(st_b_zero, 400)
                st_b_usd, res_b_usd = _invoke_post("/v1/control/budget/set", {"provider": "qwen", "limit_usd": 5.0})
                self.assertEqual(st_b_usd, 200)
                self.assertTrue(res_b_usd["ok"])
                self.assertEqual(res_b_usd["action"], "budget_set")
                self.assertEqual(res_b_usd["provider"], "qwen")
                self.assertEqual(res_b_usd["limit_usd"], 5.0)
                self.assertFalse(res_b_usd["cleared"])
                qwen_usd = next(p for p in res_b_usd["snapshot"]["providers"] if p["id"] == "qwen")
                self.assertEqual(qwen_usd["meter_kind"], "budget")
                self.assertEqual(qwen_usd["budget_limit_usd"], 5.0)

                st_b_cny, res_b_cny = _invoke_post(
                    "/v1/control/budget/set",
                    {"provider": "kimi", "limit_cny": 36.0, "cny_per_usd": 7.2, "action": "warn"},
                )
                self.assertEqual(st_b_cny, 200)
                self.assertEqual(res_b_cny["limit_usd"], 5.0)
                kimi_cny = next(p for p in res_b_cny["snapshot"]["providers"] if p["id"] == "kimi")
                self.assertEqual(kimi_cny["meter_kind"], "budget")
                self.assertEqual(kimi_cny["budget_limit_usd"], 5.0)

                st_b_clr, res_b_clr = _invoke_post("/v1/control/budget/set", {"provider": "qwen", "clear": True})
                self.assertEqual(st_b_clr, 200)
                self.assertTrue(res_b_clr["cleared"])
                self.assertIsNone(res_b_clr["limit_usd"])
                qwen_clr = next(p for p in res_b_clr["snapshot"]["providers"] if p["id"] == "qwen")
                self.assertEqual(qwen_clr["meter_kind"], "activity")
                self.assertIsNone(qwen_clr["budget_limit_usd"])

                # 6. Unknown control route returns 404.
                st_404, _ = _invoke_post("/v1/control/unknown", {})
                self.assertEqual(st_404, 404)
            finally:
                bridge.TOKEN_FILE = old_token_file
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


    def test_dynamic_provider_catalog_and_meter_kinds(self) -> None:
        import sidecar_server
        from clhub_bridge.ledger import UsageLedger

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            ledger_file = state_dir / "ledger.sqlite3"
            lg = UsageLedger(db_path=str(ledger_file))
            lg.record(provider="qwen", model="qwen3-max", input_tokens=1000, output_tokens=500, cost_usd=1.2)
            lg.record(provider="kimi", model="kimi-k3", input_tokens=500, output_tokens=200, cost_usd=0.05)

            snap = sidecar_server.collect_hud_snapshot(
                version="0.9.1",
                state_dir=state_dir,
                ledger_path=ledger_file,
                budget_status={
                    "providers": [
                        {"provider": "qwen", "limit_usd": 5.0, "spent_usd": 1.2},
                    ]
                },
                breakers_snapshot={"open_providers": ["zai"]},
            )
            by_id = {p["id"]: p for p in snap["providers"]}
            self.assertEqual(len(by_id), 12)
            self.assertIn("wenyuan_pool", by_id)
            self.assertEqual(snap["providers"][0]["id"], "agy")
            self.assertEqual(by_id["agy"]["meter_kind"], "quota")

            # L2 budget tier: qwen has $5.0 cap and $1.2 spent -> 76.0% remaining
            qwen = by_id["qwen"]
            self.assertEqual(qwen["meter_kind"], "budget")
            self.assertEqual(qwen["status"], "LIVE")
            self.assertEqual(qwen["requests_24h"], 1)
            self.assertEqual(qwen["budget_limit_usd"], 5.0)
            self.assertEqual(qwen["budget_spent_24h_usd"], 1.2)
            self.assertEqual(qwen["windows"][0]["remaining_percent"], 76.0)

            # L3 activity tier: kimi has 24h ledger request -> LIVE without fabricated windows
            kimi = by_id["kimi"]
            self.assertEqual(kimi["meter_kind"], "activity")
            self.assertEqual(kimi["status"], "LIVE")
            self.assertEqual(kimi["requests_24h"], 1)
            self.assertEqual(kimi["windows"], [])

            # L3 breaker-open provider: zai surfaces LIVE with breaker_open=True
            zai = by_id["zai"]
            self.assertEqual(zai["meter_kind"], "activity")
            self.assertEqual(zai["status"], "LIVE")
            self.assertTrue(zai["breaker_open"])


if __name__ == "__main__":
    unittest.main()

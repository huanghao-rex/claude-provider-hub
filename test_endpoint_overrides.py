"""Unit tests for per-provider endpoint/protocol overrides and MiMo registry updates."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bridge
import model_sync
from clhub_bridge import endpoints, orchestrator, ping

ROOT = Path(__file__).resolve().parent


class TestEndpointOverrides(unittest.TestCase):
    def test_mimo_registry_defaults_to_official_anthropic_endpoint(self) -> None:
        doc = json.loads((ROOT / "providers.json").read_text(encoding="utf-8"))
        by_id = {p["id"]: p for p in doc["providers"]}
        mimo = by_id["mimo"]
        self.assertEqual(mimo["protocol"], "anthropic")
        self.assertEqual(mimo["base_url"], "https://api.xiaomimimo.com/anthropic")
        self.assertEqual(mimo["default_model"], "mimo-v2.6-pro")
        self.assertIn("mimo-v2.6-pro", mimo["models"])
        self.assertIn("mimo-v1", mimo["models"])

        # All 6 Chinese domestic models default to mainland direct endpoints (overseas available via preset)
        self.assertEqual(by_id["deepseek"]["base_url"], "https://api.deepseek.com/anthropic")
        self.assertEqual(by_id["kimi"]["base_url"], "https://api.moonshot.cn/anthropic")
        self.assertEqual(by_id["zai"]["base_url"], "https://open.bigmodel.cn/api/anthropic")
        self.assertEqual(by_id["qwen"]["base_url"], "https://dashscope.aliyuncs.com/compatible-mode/v1")
        self.assertEqual(by_id["minimax"]["base_url"], "https://api.minimaxi.com/anthropic")

    def test_save_load_apply_and_clear_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Zhipu CN override
            res = endpoints.apply_preset("zai", "cn", endpoints_dir=tmp)
            self.assertEqual(res["base_url"], "https://open.bigmodel.cn/api/anthropic")
            self.assertEqual(res["protocol"], "anthropic")
            self.assertTrue(os.path.isfile(res["path"]))
            self.assertEqual(os.stat(res["path"]).st_mode & 0o777, 0o600)

            base_zai = {
                "id": "zai",
                "protocol": "anthropic",
                "base_url": "https://api.z.ai/api/anthropic",
                "default_model": "glm-5.3",
                "models": ["glm-5.3"],
            }
            merged = endpoints.apply_endpoint_override(base_zai, endpoints_dir=tmp)
            self.assertEqual(merged["base_url"], "https://open.bigmodel.cn/api/anthropic")
            self.assertEqual(merged["endpoint_preset"], "cn")
            self.assertTrue(merged["endpoint_overridden"])
            # Original dict must not be mutated
            self.assertEqual(base_zai["base_url"], "https://api.z.ai/api/anthropic")

            # 2. Qwen Coding Plan flips protocol from openai-chat -> anthropic and sets model
            endpoints.apply_preset("qwen", "cn_coding", endpoints_dir=tmp)
            base_qwen = {
                "id": "qwen",
                "protocol": "openai-chat",
                "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "default_model": "qwen3-max",
                "models": ["qwen3-max"],
            }
            merged_qwen = endpoints.apply_endpoint_override(base_qwen, endpoints_dir=tmp)
            self.assertEqual(merged_qwen["protocol"], "anthropic")
            self.assertEqual(merged_qwen["base_url"], "https://coding.dashscope.aliyuncs.com/apps/anthropic")
            self.assertEqual(merged_qwen["default_model"], "qwen3.7-plus")
            self.assertEqual(merged_qwen["endpoint_default_model"], "qwen3.7-plus")
            self.assertIn("qwen3.7-plus", merged_qwen["models"])

            # 2b. Kimi Code subscription preset switches to api.kimi.com/coding + kimi-for-coding
            endpoints.apply_preset("kimi", "coding", endpoints_dir=tmp)
            base_kimi = {
                "id": "kimi",
                "protocol": "anthropic",
                "base_url": "https://api.moonshot.cn/anthropic",
                "default_model": "kimi-k3",
                "models": ["kimi-k3"],
            }
            merged_kimi = endpoints.apply_endpoint_override(base_kimi, endpoints_dir=tmp)
            self.assertEqual(merged_kimi["protocol"], "anthropic")
            self.assertEqual(merged_kimi["base_url"], "https://api.kimi.com/coding")
            self.assertEqual(merged_kimi["default_model"], "kimi-for-coding")
            self.assertEqual(merged_kimi["endpoint_default_model"], "kimi-for-coding")
            self.assertIn("kimi-for-coding", merged_kimi["models"])

            # 3. Clear restores defaults
            self.assertTrue(endpoints.clear_endpoint_override("zai", endpoints_dir=tmp))
            self.assertFalse(endpoints.clear_endpoint_override("zai", endpoints_dir=tmp))
            restored = endpoints.apply_endpoint_override(base_zai, endpoints_dir=tmp)
            self.assertEqual(restored["base_url"], "https://api.z.ai/api/anthropic")
            self.assertFalse(restored.get("endpoint_overridden", False))

    def test_validation_rejects_bad_urls_traversal_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                endpoints.save_endpoint_override("../evil", base_url="https://example.com", endpoints_dir=tmp)
            with self.assertRaises(ValueError):
                endpoints.save_endpoint_override("zai", base_url="file:///etc/passwd", endpoints_dir=tmp)
            with self.assertRaises(ValueError):
                endpoints.save_endpoint_override("zai", base_url="https://user:pass@example.com", endpoints_dir=tmp)
            with self.assertRaises(ValueError):
                endpoints.save_endpoint_override("zai", base_url="https://example.com", protocol="invalid", endpoints_dir=tmp)

            # A malformed file containing secret-like keys must be ignored defensively
            bad_file = Path(tmp) / "kimi.json"
            bad_file.write_text(
                json.dumps({"base_url": "https://api.moonshot.cn/anthropic", "api_key": "sk-leak"}),
                encoding="utf-8",
            )
            self.assertIsNone(endpoints.load_endpoint_override("kimi", endpoints_dir=tmp))

    def test_bridge_ping_orchestrator_and_model_sync_honor_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            endpoints.apply_preset("kimi", "cn", endpoints_dir=tmp)
            endpoints.apply_preset("minimax", "cn", endpoints_dir=tmp)
            endpoints.apply_preset("mimo", "token_plan_cn", endpoints_dir=tmp)
            endpoints.apply_preset("qwen", "cn_coding", endpoints_dir=tmp)

            with mock.patch.dict(os.environ, {"CLHUB_ENDPOINTS_DIR": tmp}):
                # bridge.py
                kimi = bridge.get_provider("kimi")
                self.assertIsNotNone(kimi)
                self.assertEqual(kimi["base_url"], "https://api.moonshot.cn/anthropic")
                qwen = bridge.get_provider("qwen")
                self.assertEqual(qwen["protocol"], "anthropic")
                self.assertEqual(qwen["base_url"], "https://coding.dashscope.aliyuncs.com/apps/anthropic")
                mimo = bridge.get_provider("mimo")
                self.assertEqual(mimo["base_url"], "https://token-plan-cn.xiaomimimo.com/anthropic")

                # ping.py
                ping_providers = {p["id"]: p for p in ping.load_providers(str(ROOT / "providers.json"))}
                self.assertEqual(ping_providers["minimax"]["base_url"], "https://api.minimaxi.com/anthropic")
                self.assertEqual(ping_providers["qwen"]["protocol"], "anthropic")

                # orchestrator.py
                orch_qwen = orchestrator._find_provider("qwen", ROOT / "providers.json")
                self.assertIsNotNone(orch_qwen)
                self.assertEqual(orch_qwen["base_url"], "https://coding.dashscope.aliyuncs.com/apps/anthropic")
                self.assertEqual(orch_qwen["protocol"], "anthropic")

                # model_sync.py
                sync_mimo = model_sync.get_registry_provider("mimo", str(ROOT / "providers.json"))
                self.assertEqual(sync_mimo["base_url"], "https://token-plan-cn.xiaomimimo.com/anthropic")

    def test_clhub_cli_list_check_and_endpoint_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir(parents=True)
            ep_dir = fake_home / ".config" / "clhub" / "endpoints"
            env = dict(os.environ, HOME=str(fake_home), CLHUB_ENDPOINTS_DIR=str(ep_dir))
            # Clear any host provider env vars so test is deterministic
            for k in ("ZAI_API_KEY", "ZHIPUAI_API_KEY", "DASHSCOPE_API_KEY", "QWEN_API_KEY"):
                env.pop(k, None)

            # Set Qwen Coding Plan via CLI
            res = subprocess.run(
                [str(ROOT / "clhub"), "endpoint", "preset", "qwen", "cn_coding", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["base_url"], "https://coding.dashscope.aliyuncs.com/apps/anthropic")
            self.assertEqual(out["protocol"], "anthropic")

            # Verify `clhub list --json` reflects overridden endpoint & protocol
            list_res = subprocess.run(
                [str(ROOT / "clhub"), "list", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(list_res.returncode, 0, list_res.stderr)
            providers = {p["id"]: p for p in json.loads(list_res.stdout)["providers"]}
            self.assertEqual(providers["qwen"]["protocol"], "anthropic")
            self.assertEqual(providers["qwen"]["base_url"], "https://coding.dashscope.aliyuncs.com/apps/anthropic")
            self.assertEqual(providers["qwen"]["endpoint_preset"], "cn_coding")
            self.assertTrue(providers["qwen"]["endpoint_overridden"])

            # Verify `clhub check qwen --dry-run --json` reflects overridden Anthropic endpoint & model
            chk_res = subprocess.run(
                [str(ROOT / "clhub"), "check", "qwen", "--dry-run", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk_res.returncode, 0, chk_res.stderr)
            chk = json.loads(chk_res.stdout)
            self.assertEqual(chk["protocol"], "anthropic")
            self.assertEqual(chk["upstream_endpoint"], "https://coding.dashscope.aliyuncs.com/apps/anthropic/v1/messages")
            self.assertEqual(chk["effective_model"], "qwen3.7-plus")
            self.assertTrue(chk["endpoint_overridden"])

            # Clear via CLI and confirm restored
            clr = subprocess.run(
                [str(ROOT / "clhub"), "endpoint", "clear", "qwen", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(clr.returncode, 0, clr.stderr)
            self.assertTrue(json.loads(clr.stdout)["cleared"])

            chk2 = subprocess.run(
                [str(ROOT / "clhub"), "check", "qwen", "--dry-run", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk2.returncode, 0, chk2.stderr)
            chk2_doc = json.loads(chk2.stdout)
            self.assertEqual(chk2_doc["protocol"], "openai-chat")
            self.assertFalse(chk2_doc["endpoint_overridden"])

    def test_prefer_saved_key_flag_beats_stale_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            keys_dir = fake_home / ".config" / "clhub" / "keys"
            keys_dir.mkdir(parents=True)
            (keys_dir / "deepseek").write_text("sk-saved-fresh-1234\n", encoding="utf-8")

            env_default = dict(os.environ, HOME=str(fake_home), DEEPSEEK_API_KEY="sk-stale-env-9999")
            r1 = subprocess.run(
                [str(ROOT / "clhub"), "check", "deepseek", "--dry-run", "--json"],
                env=env_default,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            d1 = json.loads(r1.stdout)
            self.assertEqual(d1["key_source"], "env:DEEPSEEK_API_KEY")

            env_prefer = dict(env_default, CLHUB_PREFER_SAVED_KEY="1")
            r2 = subprocess.run(
                [str(ROOT / "clhub"), "check", "deepseek", "--dry-run", "--json"],
                env=env_prefer,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            d2 = json.loads(r2.stdout)
            self.assertTrue(d2["key_source"].startswith("file:"))
            self.assertEqual(d2["key_preview"], "sk-s...1234")


if __name__ == "__main__":
    unittest.main()

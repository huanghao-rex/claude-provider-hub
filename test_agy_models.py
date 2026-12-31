import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest import mock

import bridge


REPO_DIR = os.path.dirname(os.path.abspath(__file__))

EXPECTED_AGY_SPECS = [
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
    ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
    ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
    ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
    ("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
    ("gemini-helium-high", "Gemini Helium (High)"),
    ("gemini-helium-medium", "Gemini Helium (Medium)"),
    ("gemini-helium-low", "Gemini Helium (Low)"),
    ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
    ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
    ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
    ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
    ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
]


class TestAgyModelsSync(unittest.TestCase):
    def test_providers_json_contains_all_23_agy_models(self):
        with open(os.path.join(REPO_DIR, "providers.json"), encoding="utf-8") as f:
            providers = json.load(f)["providers"]
        agy = next(p for p in providers if p["id"] == "agy")
        expected_ids = [model_id for model_id, _ in EXPECTED_AGY_SPECS]
        self.assertEqual(agy["default_model"], "gemini-helium-high")
        self.assertEqual(agy["context"], 52000)
        self.assertEqual(agy["models"], expected_ids)
        self.assertEqual(len(agy["models"]), len(set(agy["models"])))

    def test_clhub_model_picker_syncs_all_23_models_and_preserves_profile_state(self):
        expected_ids = [model_id for model_id, _ in EXPECTED_AGY_SPECS]
        expected_labels = dict(EXPECTED_AGY_SPECS)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = os.path.join(tmp, "settings.json")
            cache_path = os.path.join(tmp, "models_cache.json")
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "model": "claude-opus-5-5-high",
                        "hooks": {"PreToolUse": [{"matcher": "Edit"}]},
                        "modelPicker": {"replaceBuiltInOptions": True, "options": []},
                    },
                    f,
                )
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "schema_version": 1,
                        "providers": {
                            "agy": {
                                "synced_at": 9999999999,
                                "source": "test",
                                "models": [{"id": mid, "label": lbl} for mid, lbl in EXPECTED_AGY_SPECS],
                            }
                        },
                    },
                    f,
                )

            env = os.environ.copy()
            env["CLHUB_MODELS_CACHE_FILE"] = cache_path
            proc = subprocess.run(
                [sys.executable, os.path.join(REPO_DIR, "model_sync.py"), "picker", tmp, "agy"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            with open(settings_path, encoding="utf-8") as f:
                settings = json.load(f)

            self.assertEqual(settings["model"], "claude-opus-5-5-high")
            self.assertEqual(settings["hooks"], {"PreToolUse": [{"matcher": "Edit"}]})

            picker = settings["modelPicker"]
            self.assertTrue(picker["replaceBuiltInOptions"])
            options = picker["options"]
            self.assertEqual([o["model"] for o in options], expected_ids)
            for opt in options:
                self.assertEqual(opt["label"], expected_labels[opt["model"]])
                self.assertTrue(opt["description"].strip())
                self.assertIn(opt["behavesAs"], ("claude-sonnet-4-6", "claude-opus-4-6"))

    def test_resolve_agy_model_supports_all_23_models_aliases_and_providers_fallback(self):
        expected_ids = [model_id for model_id, _ in EXPECTED_AGY_SPECS]
        for model_id in expected_ids:
            self.assertEqual(bridge.resolve_agy_model(model_id), model_id)
            self.assertEqual(bridge.resolve_agy_model(f"{model_id}[1m]"), model_id)
            self.assertEqual(bridge.resolve_agy_model(f"{model_id}-thinking"), model_id)
            self.assertEqual(bridge.resolve_agy_model(f"{model_id}-thinking[1m]"), model_id)

        alias_cases = {
            "gemini-3.8-flash": "gemini-3.8-flash-high",
            "gemini-4-neon": "gemini-4-neon-high",
            "gemini-4-carbon": "gemini-4-carbon-medium",
            "gemini-helium": "gemini-helium-high",
            "gemini-4-hydrogen": "gemini-4-hydrogen-high",
            "gemini-4-argon": "gemini-4-argon-high",
            "gemini-pro-orchestrator": "gemini-pro-orchestrator",
            "gemini-pro-orchestrator-g1-pro": "gemini-pro-orchestrator-argon",
            "claude-sonnet-5-5": "claude-sonnet-5-5-high",
            "claude-opus-5-5": "claude-opus-5-5-high",
            "gpt-oss-120b": "gpt-oss-120b-medium",
        }
        for alias, target in alias_cases.items():
            self.assertEqual(bridge.resolve_agy_model(alias), target)

        with tempfile.TemporaryDirectory() as tmp:
            providers_path = os.path.join(tmp, "providers.json")
            with open(providers_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "providers": [
                            {
                                "id": "agy",
                                "models": ["custom-partner-pro"],
                            }
                        ]
                    },
                    f,
                )
            cache_path = os.path.join(tmp, "models_cache.json")
            with mock.patch.dict(os.environ, {"CLHUB_MODELS_CACHE_FILE": cache_path}), mock.patch.object(
                bridge, "PROVIDERS_FILE", providers_path
            ):
                self.assertEqual(bridge.resolve_agy_model("custom-partner-pro"), "custom-partner-pro")
                self.assertEqual(bridge.resolve_agy_model("custom-partner-pro[1m]"), "custom-partner-pro")
                with self.assertRaises(ValueError):
                    bridge.resolve_agy_model("not-an-agy-model")


class TestBridgeAgyDispatch(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

        self.quota_file = os.path.join(self.tmpdir.name, "quota.json")
        self.models_cache_file = os.path.join(self.tmpdir.name, "models_cache.json")
        self.log_file = os.path.join(self.tmpdir.name, "agy_invocations.jsonl")
        self.stub_bin = os.path.join(self.tmpdir.name, "fake_agy.py")

        stub_code = (
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"log_path = {self.log_file!r}\n"
            "with open(log_path, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "_ = sys.stdin.read()\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'CLAGY_OK', 'usage': {'output_tokens': 1}}}))\n"
        )
        with open(self.stub_bin, "w", encoding="utf-8") as f:
            f.write(stub_code)
        os.chmod(self.stub_bin, os.stat(self.stub_bin).st_mode | stat.S_IXUSR)

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "CLHUB_AGY_STATE_FILE": self.quota_file,
                "CLHUB_MODELS_CACHE_FILE": self.models_cache_file,
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.token_patch = mock.patch.object(bridge, "get_or_create_bridge_token", return_value="test-token")
        self.token_patch.start()
        self.addCleanup(self.token_patch.stop)

        self.bin_patch = mock.patch.object(bridge, "AGY_BIN", self.stub_bin)
        self.bin_patch.start()
        self.addCleanup(self.bin_patch.stop)

        self.server = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.ClagyHandler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _request_json(self, path, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Authorization": "Bearer test-token"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=headers,
            method="POST" if data is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_get_models_returns_all_23_models_and_complete_fallback(self):
        expected_ids = [model_id for model_id, _ in EXPECTED_AGY_SPECS]
        status, body = self._request_json("/agy/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in body["data"]], expected_ids)

        with mock.patch.object(bridge, "get_provider", return_value=None):
            status, fallback_body = self._request_json("/agy/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(set(item["id"] for item in fallback_body["data"]), set(expected_ids))

    def test_handle_agy_effort_flags_by_model(self):
        cases = [
            ("gemini-pro-orchestrator-neon", "gemini-pro-orchestrator-neon", False),
            ("gemini-pro-orchestrator", "gemini-pro-orchestrator", False),
            ("gemini-pro-orchestrator-argon", "gemini-pro-orchestrator-argon", False),
            ("gemini-4-carbon-medium", "gemini-4-carbon-medium", False),
            ("gemini-4-neon-xhigh", "gemini-4-neon-xhigh", False),
            ("gemini-helium-high", "gemini-helium-high", False),
            ("gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-xhigh", False),
            ("claude-opus-5-5-high", "claude-opus-5-5-high", False),
            ("claude-sonnet-5-5-medium", "claude-sonnet-5-5-medium", False),
            ("gpt-oss-120b-medium", "gpt-oss-120b-medium", False),
            ("gemini-future-unsuffixed", "gemini-future-unsuffixed", True),
        ]
        for idx, (requested_model, expected_agy_model, expect_effort_low) in enumerate(cases):
            status, body = self._request_json(
                "/agy/v1/messages",
                payload={
                    "model": requested_model,
                    "max_tokens": 32,
                    "stream": False,
                    "messages": [{"role": "user", "content": "Reply with CLAGY_OK"}],
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["model"], requested_model)
            self.assertEqual(body["content"][0]["text"], "CLAGY_OK")

            with open(self.log_file, encoding="utf-8") as f:
                recorded_cmds = [json.loads(line) for line in f]
            argv = recorded_cmds[idx]
            model_pos = argv.index("--model")
            self.assertEqual(argv[model_pos + 1], expected_agy_model)
            if expect_effort_low:
                effort_pos = argv.index("--effort")
                self.assertEqual(argv[effort_pos + 1], "low")
            else:
                self.assertNotIn("--effort", argv, f"--effort must not be passed for {expected_agy_model}")

    def test_installed_claude_accepts_model_picker_and_non_default_models(self):
        claude_bin = shutil.which("claude")
        self.assertIsNotNone(claude_bin, "installed claude CLI is required for integration check")

        profile_dir = os.path.join(self.tmpdir.name, "claude-profile")
        os.makedirs(profile_dir, exist_ok=True)
        init_proc = subprocess.run(
            [sys.executable, os.path.join(REPO_DIR, "model_sync.py"), "picker", profile_dir, "agy"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(init_proc.returncode, 0, init_proc.stderr)
        settings_path = os.path.join(profile_dir, "settings.json")

        cli_env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE") and not k.startswith("ANTHROPIC")}
        cli_env.update(
            {
                "CLAUDE_CONFIG_DIR": profile_dir,
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self.port}/agy",
                "ANTHROPIC_API_KEY": "test-token",
                "DISABLE_TELEMETRY": "1",
                "DISABLE_ERROR_REPORTING": "1",
            }
        )

        sampled_models = [
            "gemini-pro-orchestrator-neon",
            "gemini-pro-orchestrator",
            "gemini-pro-orchestrator-argon",
            "gemini-4-carbon-medium",
            "gemini-4-neon-xhigh",
            "claude-opus-5-5-high",
            "gpt-oss-120b-medium",
            "gemini-4-hydrogen-medium",
        ]
        for expected_idx, model_id in enumerate(sampled_models):
            res = subprocess.run(
                [
                    claude_bin,
                    "--bare",
                    "--setting-sources",
                    "",
                    "--settings",
                    settings_path,
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--tools",
                    "",
                    "--model",
                    model_id,
                    "--no-session-persistence",
                    "--output-format",
                    "text",
                    "-p",
                    "Reply with CLAGY_OK",
                ],
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, f"model={model_id} stderr={res.stderr}")
            self.assertIn("CLAGY_OK", res.stdout)
            self.assertNotIn("Settings Error", res.stderr)

            with open(self.log_file, encoding="utf-8") as f:
                recorded_cmds = [json.loads(line) for line in f]
            argv = recorded_cmds[expected_idx]
            model_pos = argv.index("--model")
            self.assertEqual(argv[model_pos + 1], model_id)
            self.assertNotIn("--effort", argv)


if __name__ == "__main__":
    unittest.main()

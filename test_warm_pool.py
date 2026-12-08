"""Offline tests for AGY compact window, model tiering, and warm stream-json pool."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import bridge


class WarmPoolAndDefaultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake = self.root / "fake_agy"
        self.pid_log = self.root / "pids.log"
        self.prompt_log = self.root / "prompts.jsonl"
        bridge.WARM_POOL.close_all()

        self.token_patch = patch.object(bridge, "get_or_create_bridge_token", return_value="warm-test-token")
        self.token_patch.start()
        self.bin_patch = patch.object(bridge, "AGY_BIN", str(self.fake))
        self.bin_patch.start()
        self.env_patch = patch.dict(os.environ, {
            "CLHUB_AGY_WARM_POOL": "1",
            "CLHUB_AGY_TIMEOUT": "5",
            "CLHUB_AGY_INACTIVITY_TIMEOUT": "3",
            "CLHUB_AGY_MAX_STEPS": "4",
            "CLHUB_AGY_STATE_FILE": str(self.root / "quota.json"),
            "CLHUB_AGY_ACCOUNTS_DIR": str(self.root / "empty-accounts"),
        })
        self.env_patch.start()

        self.server = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.ClagyHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        bridge.WARM_POOL.close_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.env_patch.stop()
        self.bin_patch.stop()
        self.token_patch.stop()
        self.tmp.cleanup()

    def write_ndjson_stub(self):
        code = f"""#!/usr/bin/env python3
import json, os, sys
pid = os.getpid()
with open({str(self.pid_log)!r}, "a") as f:
    f.write(f"{{pid}} {{' '.join(sys.argv[1:])}}\\n")
turn = 0
step_cursor = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    prompt = msg["message"]["content"]
    with open({str(self.prompt_log)!r}, "a") as f:
        f.write(json.dumps({{"pid": pid, "turn": turn, "prompt": prompt}}) + "\\n")
    if turn == 0:
        print(json.dumps({{"event": "init", "init": {{"model": "gemini-4-hydrogen-medium"}}}}), flush=True)
    if "TRIGGER_RUNAWAY" in prompt:
        for offset in range(10):
            print(json.dumps({{"event": "step_update", "step_update": {{"step_index": step_cursor + offset, "step_type": "tool" if offset else "user_input"}}}}), flush=True)
        continue
    print(json.dumps({{"event": "step_update", "step_update": {{"step_index": step_cursor, "step_type": "user_input"}}}}), flush=True)
    if "USE_TOOL_ONCE" in prompt:
        resp = 'Checking.\\n<tool_call>\\n{{"name": "Read", "arguments": {{"file_path": "/tmp/x"}}}}\\n</tool_call>'
    else:
        resp = f"REPLY_PID={{pid}}_TURN={{turn}}"
    print(json.dumps({{"event": "step_update", "step_update": {{"step_index": step_cursor + 1, "step_type": "agent_response", "text_delta": resp}}}}), flush=True)
    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": resp, "usage": {{"output_tokens": 5}}}}}}), flush=True)
    step_cursor += 3
    turn += 1
"""
        self.fake.write_text(code)
        self.fake.chmod(0o700)

    def post_messages(self, payload):
        req = urllib.request.Request(
            f"{self.base_url}/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": "Bearer warm-test-token", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            resp = self.opener.open(req, timeout=5)
        except urllib.error.HTTPError as err:
            resp = err
        with resp:
            return resp.status, resp.read().decode("utf-8")

    def test_warm_session_reuses_process_for_exact_continuation_and_isolates_mismatch(self):
        self.write_ndjson_stub()
        sys_msg = "System prompt anchor"
        tools = [{"name": "Read", "description": "Read file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}}}]

        # Turn 1: requests a tool call
        st1, body1 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "system": sys_msg,
            "tools": tools,
            "messages": [{"role": "user", "content": "USE_TOOL_ONCE"}],
        })
        self.assertEqual(st1, 200, body1)
        data1 = json.loads(body1)
        self.assertEqual(data1["stop_reason"], "tool_use")
        assistant_msg1 = {"role": "assistant", "content": data1["content"]}
        tool_id = next(b["id"] for b in data1["content"] if b["type"] == "tool_use")

        # Turn 2: exact continuation with tool_result -> MUST reuse same PID and send delta only
        st2, body2 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "system": sys_msg,
            "tools": tools,
            "messages": [
                {"role": "user", "content": "USE_TOOL_ONCE"},
                assistant_msg1,
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "FILE_OK"}]},
            ],
        })
        self.assertEqual(st2, 200, body2)
        data2 = json.loads(body2)
        text2 = data2["content"][0]["text"]
        self.assertIn("_TURN=1", text2)

        # Turn 3: unrelated/compacted conversation -> MUST NOT reuse Turn 2 process
        st3, body3 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "system": sys_msg,
            "tools": tools,
            "messages": [{"role": "user", "content": "Fresh compacted session"}],
        })
        self.assertEqual(st3, 200, body3)
        data3 = json.loads(body3)
        self.assertIn("_TURN=0", data3["content"][0]["text"])

        pids_invoked = self.pid_log.read_text().splitlines()
        self.assertEqual(len(pids_invoked), 2)
        self.assertIn("--input-format stream-json", pids_invoked[0])

        prompts = [json.loads(line) for line in self.prompt_log.read_text().splitlines()]
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[0]["pid"], prompts[1]["pid"])
        self.assertNotEqual(prompts[1]["pid"], prompts[2]["pid"])
        self.assertNotIn("System prompt anchor", prompts[1]["prompt"])
        self.assertIn("FILE_OK", prompts[1]["prompt"])

    def test_runaway_steps_abort_on_warm_turn_and_drop_process(self):
        self.write_ndjson_stub()
        st1, body1 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "messages": [{"role": "user", "content": "Hello"}],
        })
        self.assertEqual(st1, 200, body1)
        data1 = json.loads(body1)

        st2, body2 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": data1["content"]},
                {"role": "user", "content": "TRIGGER_RUNAWAY"},
            ],
        })
        self.assertEqual(st2, 502, body2)
        self.assertIn("maximum internal step limit", body2)
        self.assertEqual(bridge.WARM_POOL.size(), 0)

    def test_clhub_agy_exports_compact_window_and_tiered_models(self):
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os\n"
            "keys = [\n"
            "  'CLAUDE_CODE_MAX_CONTEXT_TOKENS',\n"
            "  'CLAUDE_CODE_AUTO_COMPACT_WINDOW',\n"
            "  'DISABLE_PROMPT_CACHING',\n"
            "  'ANTHROPIC_MODEL',\n"
            "  'ANTHROPIC_DEFAULT_SONNET_MODEL',\n"
            "  'ANTHROPIC_DEFAULT_OPUS_MODEL',\n"
            "  'ANTHROPIC_DEFAULT_HAIKU_MODEL',\n"
            "  'CLAUDE_CODE_SUBAGENT_MODEL',\n"
            "]\n"
            "print(json.dumps({k: os.environ.get(k) for k in keys}))\n"
        )
        fake_claude.chmod(0o700)

        # Fake health-check responder on a dummy port so ensure_bridge exits fast
        from http.server import BaseHTTPRequestHandler, HTTPServer
        fp = bridge.BRIDGE_FINGERPRINT

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"status": "clhub", "fingerprint": fp, "active_requests": 0}).encode())
            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            clhub_copy = self.root / "clhub"
            src = (ROOT / "clhub").read_text()
            src = src.replace("BRIDGE_PORT=58488", f"BRIDGE_PORT={srv.server_port}")
            src = src.replace('REGISTRY="$DIR/providers.json"', f'REGISTRY="{ROOT / "providers.json"}"')
            src = src.replace('BRIDGE_SCRIPT="$DIR/bridge.py"', f'BRIDGE_SCRIPT="{ROOT / "bridge.py"}"')
            clhub_copy.write_text(src)
            clhub_copy.chmod(0o700)

            env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}", HOME=str(self.root), CLHUB_AUTO_SYNC_MODELS="0")
            env.pop("DISABLE_PROMPT_CACHING", None)
            env.pop("CLHUB_MODEL", None)
            env.pop("CLAGY_MODEL", None)
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "39000"
            res = subprocess.run([str(clhub_copy), "agy"], env=env, capture_output=True, text=True, check=True)
            exported = json.loads(res.stdout)
            self.assertEqual(exported["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "52000")
            self.assertIsNone(exported["CLAUDE_CODE_AUTO_COMPACT_WINDOW"])
            self.assertIsNone(exported["DISABLE_PROMPT_CACHING"])
            self.assertIsNone(exported["ANTHROPIC_MODEL"])
            self.assertEqual(exported["ANTHROPIC_DEFAULT_SONNET_MODEL"], "gemini-4-carbon-medium")
            self.assertEqual(exported["ANTHROPIC_DEFAULT_OPUS_MODEL"], "gemini-4-hydrogen-high")
            self.assertEqual(exported["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "gemini-3.8-flash-medium")
            self.assertEqual(exported["CLAUDE_CODE_SUBAGENT_MODEL"], "gemini-3.8-flash-high")
            settings = json.loads((self.root / ".claude-agy" / "settings.json").read_text())
            self.assertEqual(settings["model"], "gemini-4-hydrogen-medium")

            # --bare ignores settings.json so clhub must fall back to ANTHROPIC_MODEL
            res_bare = subprocess.run([str(clhub_copy), "agy", "--bare"], env=env, capture_output=True, text=True, check=True)
            exported_bare = json.loads(res_bare.stdout)
            self.assertEqual(exported_bare["ANTHROPIC_MODEL"], "gemini-4-hydrogen-medium")

            # Explicit CLHUB_MODEL still overrides via ANTHROPIC_MODEL
            res_override = subprocess.run(
                [str(clhub_copy), "agy"],
                env=dict(env, CLHUB_MODEL="gemini-4-neon-high"),
                capture_output=True,
                text=True,
                check=True,
            )
            exported_override = json.loads(res_override.stdout)
            self.assertEqual(exported_override["ANTHROPIC_MODEL"], "gemini-4-neon-high")

            # Large-context provider (>=100k compact window) keeps CLAUDE_CODE_AUTO_COMPACT_WINDOW
            res_ds = subprocess.run(
                [str(clhub_copy), "deepseek"],
                env=dict(env, DEEPSEEK_API_KEY="sk-test"),
                capture_output=True,
                text=True,
                check=True,
            )
            exported_ds = json.loads(res_ds.stdout)
            self.assertEqual(exported_ds["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "750000")
            self.assertIsNone(exported_ds["DISABLE_PROMPT_CACHING"])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join()

    def test_warm_pool_defaults_tool_order_resilience_and_health_stats(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLHUB_AGY_WARM_TTL", None)
            os.environ.pop("CLHUB_AGY_MAX_POOL", None)
            self.assertEqual(bridge.WARM_POOL._ttl(), 900.0)
            self.assertEqual(bridge.WARM_POOL._max_size(), 6)

        self.write_ndjson_stub()
        tool_a = {"name": "Bash", "description": "Run cmd", "input_schema": {"type": "object", "properties": {"cmd": {"type": "string"}}}}
        tool_b = {"name": "Read", "description": "Read file", "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}}}

        st1, body1 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "system": "System A",
            "tools": [tool_b, tool_a],
            "messages": [{"role": "user", "content": "Hello"}],
        })
        self.assertEqual(st1, 200, body1)
        data1 = json.loads(body1)

        # Reordered tools [tool_a, tool_b] must still hit warm pool!
        st2, body2 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "system": "System A",
            "tools": [tool_a, tool_b],
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": data1["content"]},
                {"role": "user", "content": "Next turn"},
            ],
        })
        self.assertEqual(st2, 200, body2)
        self.assertIn("_TURN=1", json.loads(body2)["content"][0]["text"])

        # System change must miss with reason=system_changed
        data2 = json.loads(body2)
        st3, body3 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "system": "System B",
            "tools": [tool_a, tool_b],
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": data1["content"]},
                {"role": "user", "content": "Next turn"},
                {"role": "assistant", "content": data2["content"]},
                {"role": "user", "content": "Changed sys"},
            ],
        })
        self.assertEqual(st3, 200, body3)
        self.assertIn("_TURN=0", json.loads(body3)["content"][0]["text"])

        with self.opener.open(f"{self.base_url}/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        wp = health["warm_pool"]
        self.assertGreaterEqual(wp["hits"], 1)
        self.assertIn("system_changed", wp["misses_by_reason"])
        self.assertIn("telemetry", health)

    def test_zombie_warm_session_recovers_with_single_cold_retry(self):
        fail_marker = self.root / "failed_once"
        code = f"""#!/usr/bin/env python3
import json, os, sys
pid = os.getpid()
with open({str(self.pid_log)!r}, "a") as f:
    f.write(f"{{pid}}\\n")
turn = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    if turn == 0:
        print(json.dumps({{"event": "init", "init": {{"model": "gemini-4-hydrogen-medium"}}}}), flush=True)
    if turn == 1 and not os.path.exists({str(fail_marker)!r}):
        open({str(fail_marker)!r}, "w").close()
        sys.stderr.write("broken warm pipe")
        sys.exit(1)
    print(json.dumps({{"event": "step_update", "step_update": {{"step_index": 0, "step_type": "user_input"}}}}), flush=True)
    resp = f"RECOVERED_PID={{pid}}_TURN={{turn}}"
    print(json.dumps({{"event": "step_update", "step_update": {{"step_index": 1, "step_type": "agent_response", "text_delta": resp}}}}), flush=True)
    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": resp, "usage": {{"output_tokens": 4}}}}}}), flush=True)
    turn += 1
"""
        self.fake.write_text(code)
        self.fake.chmod(0o700)

        st1, body1 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "messages": [{"role": "user", "content": "First"}],
        })
        self.assertEqual(st1, 200, body1)
        data1 = json.loads(body1)

        st2, body2 = self.post_messages({
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "messages": [
                {"role": "user", "content": "First"},
                {"role": "assistant", "content": data1["content"]},
                {"role": "user", "content": "Second"},
            ],
        })
        self.assertEqual(st2, 200, body2)
        self.assertIn("_TURN=0", json.loads(body2)["content"][0]["text"])
        self.assertEqual(len(self.pid_log.read_text().splitlines()), 2)

    def test_session_sticky_prefers_matching_warm_account_over_preferred(self):
        self.write_ndjson_stub()
        acc_dir = self.root / "accounts"
        (acc_dir / "account2" / ".gemini" / "antigravity-cli").mkdir(parents=True)
        pref_file = self.root / "preferred_account"
        pref_file.write_text("account2\n")

        with patch.dict(os.environ, {
            "CLHUB_AGY_ACCOUNTS_DIR": str(acc_dir),
            "CLHUB_AGY_PREFERRED_FILE": str(pref_file),
        }):
            # Seed warm pool directly with a session on 'default' (e.g. from earlier failover)
            pref_file.write_text("default\n")
            st1, body1 = self.post_messages({
                "model": "gemini-4-hydrogen-medium",
                "stream": False,
                "messages": [{"role": "user", "content": "Start on default"}],
            })
            self.assertEqual(st1, 200, body1)
            data1 = json.loads(body1)

            # Switch preferred back to account2: continuation MUST stay sticky on default's warm session!
            pref_file.write_text("account2\n")
            st2, body2 = self.post_messages({
                "model": "gemini-4-hydrogen-medium",
                "stream": False,
                "messages": [
                    {"role": "user", "content": "Start on default"},
                    {"role": "assistant", "content": data1["content"]},
                    {"role": "user", "content": "Continue sticky"},
                ],
            })
            self.assertEqual(st2, 200, body2)
            self.assertIn("_TURN=1", json.loads(body2)["content"][0]["text"])
            self.assertEqual(len(self.pid_log.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()

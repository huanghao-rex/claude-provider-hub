"""Comprehensive offline unit & local-HTTP tests for clhub v0.3.0 P0-1 ~ P0-4."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import bridge
from clhub_bridge.agy_usage import (
    bucket_status_for_model,
    format_usage_summary,
    parse_usage_json,
)
from clhub_bridge.breaker import (
    CircuitBreaker,
    ErrorKind,
    classify_upstream_error,
    plan_fallback_chain,
)
from clhub_bridge.router import SessionUsageLRU, route_request
from clhub_bridge.tool_args import parse_tool_call_json, repair_tool_json
from clhub_bridge.transformers import (
    OpenAIToAnthropicSSETranslator,
    anthropic_to_openai_chat,
    estimate_tokens,
    openai_response_to_anthropic,
    rectify_anthropic_payload,
    request_has_multimodal,
)


SAMPLE_USAGE_JSON = json.dumps({
    "conversation_id": "",
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.40, "reset_time": "2026-12-03T07:57:53Z"},
                        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.60, "reset_time": "2026-11-27T11:54:50Z"},
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.0, "reset_time": "2026-12-02T03:29:04Z"},
                        {"id": "3p-5h", "window": "5h", "disabled": True, "remaining_fraction": 1},
                    ],
                },
            ]
        },
    },
})


class TestP01ToolRepairAndTransformers(unittest.TestCase):
    def test_repair_tool_json_handles_malformed_llm_outputs(self):
        # Trailing comma + markdown fence
        d1, _ = repair_tool_json('```json\n{"path": "/tmp/a.py",}\n```')
        self.assertEqual(d1, {"path": "/tmp/a.py"})

        # Raw newline inside JSON string
        d2, _ = repair_tool_json('{"code": "line1\nline2"}')
        self.assertEqual(d2, {"code": "line1\nline2"})

        # Truncated JSON
        d3, _ = repair_tool_json('{"cmd": "ls -la", "nested": {"ok": true')
        self.assertEqual(d3["cmd"], "ls -la")
        self.assertEqual(d3["nested"]["ok"], True)

        # Single-quoted Python dict (must not corrupt true/false/null inside strings)
        d4, _ = repair_tool_json("{'a': 1, 'b': true, 'msg': 'is true and null'}")
        self.assertEqual(d4, {"a": 1, "b": True, "msg": "is true and null"})

        # Invalid JSON backslash escapes (e.g. regexes / Windows paths)
        d4b, _ = repair_tool_json('{"pattern": "\\d+\\w+", "path": "C:\\Users\\Projects"}')
        self.assertEqual(d4b, {"pattern": "\\d+\\w+", "path": "C:\\Users\\Projects"})

        # Unrecoverable garbage falls back safely
        d5, s5 = repair_tool_json("<<<totally broken>>>")
        self.assertEqual(d5, {})
        self.assertEqual(s5, "{}")

    def test_parse_tool_call_json_repairs_agy_xml_block(self):
        tcs, clean = bridge.parse_tool_calls(
            'Running check\n<tool_call>{"name": "Bash", "arguments": {"command": "echo hi\nworld",}}</tool_call>'
        )
        self.assertIsNotNone(tcs)
        self.assertEqual(tcs[0]["name"], "Bash")
        self.assertEqual(tcs[0]["arguments"]["command"], "echo hi\nworld")
        self.assertEqual(clean, "Running check")

    def test_parse_tool_calls_ignores_close_tag_inside_json_string(self):
        cmd = 'python3 -c \'re.findall(r"<tool_call>(.*?)</tool_call>", s); x.split("</tool_call>", 1)\''
        raw = '<tool_call>\n' + json.dumps({"name": "Bash", "arguments": {"command": cmd, "description": "inspect"}}) + '\n</tool_call>'
        tcs, clean = bridge.parse_tool_calls(raw)
        self.assertIsNotNone(tcs)
        self.assertEqual(len(tcs), 1)
        self.assertEqual(tcs[0]["name"], "Bash")
        self.assertEqual(tcs[0]["arguments"]["command"], cmd)
        self.assertEqual(clean, "")

    def test_streaming_agy_does_not_leak_embedded_close_tag_or_hallucinated_tool_result(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        fake_agy = Path(tmp) / "agy"
        cmd = 'python3 -c \'x.split("</tool_call>", 1)\''
        full_tc = '<tool_call>\n' + json.dumps({"name": "Bash", "arguments": {"command": cmd}}) + '\n</tool_call>'
        # Split chunks across the embedded </tool_call> AND across a hallucinated === Tool Result
        mid = full_tc.index("</tool_call>") + 6
        chunks = [
            full_tc[:mid],
            full_tc[mid:],
            "\n=== T",
            "ool Result (toolu_fake) ===\nfake output\n</USER_REQUEST>",
        ]
        fake_agy.write_text(
            "#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n"
            f"for c in {chunks!r}:\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'text_delta': c}}), flush=True)\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS'}}), flush=True)\n"
        )
        fake_agy.chmod(0o700)

        stack.enter_context(patch.object(bridge, "get_or_create_bridge_token", return_value="tok"))
        stack.enter_context(patch.object(bridge, "AGY_BIN", str(fake_agy)))
        stack.enter_context(patch.dict(os.environ, {
            "CLHUB_AGY_STATE_FILE": os.path.join(tmp, "quota.json"),
            "CLHUB_AGY_ACCOUNTS_DIR": os.path.join(tmp, "no-accounts"),
            "CLHUB_AGY_PREFERRED_FILE": os.path.join(tmp, "no-pref"),
            "CLHUB_FALLBACK_PROVIDER": "none",
            "CLHUB_AGY_USAGE_PROBE": "0",
        }))
        srv = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.ClagyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        stack.callback(srv.server_close)
        stack.callback(srv.shutdown)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_port}/v1/messages",
            data=json.dumps({
                "model": "gemini-4-hydrogen-medium",
                "stream": True,
                "messages": [{"role": "user", "content": "check"}],
            }).encode(),
            headers={"Authorization": "Bearer tok", "Content-Type": "application/json"},
        )
        with opener.open(req, timeout=5) as resp:
            sse = resp.read().decode("utf-8")

        self.assertIn('"type": "tool_use"', sse)
        self.assertIn('"name": "Bash"', sse)
        deltas = []
        for line in sse.splitlines():
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                if ev.get("type") == "content_block_delta" and ev["delta"].get("type") == "input_json_delta":
                    deltas.append(ev["delta"]["partial_json"])
        self.assertEqual(json.loads("".join(deltas)), {"command": cmd})
        self.assertNotIn("ool Result", sse)
        self.assertNotIn("</USER_REQUEST>", sse)
        self.assertNotIn('"type": "text_delta"', sse)

    def test_parse_tool_calls_handles_unclosed_tag_and_single_quoted_embedded_close(self):
        tcs1, clean1 = bridge.parse_tool_calls('<tool_call>\n{"name": "Bash", "arguments": {"command": "ls"}}')
        self.assertIsNotNone(tcs1)
        self.assertEqual(tcs1[0]["name"], "Bash")
        self.assertEqual(tcs1[0]["arguments"], {"command": "ls"})
        self.assertEqual(clean1, "")

        raw2 = "<tool_call>{'name': 'Bash', 'arguments': {'command': 'echo </tool_call>'}}</tool_call>"
        tcs2, clean2 = bridge.parse_tool_calls(raw2)
        self.assertIsNotNone(tcs2)
        self.assertEqual(tcs2[0]["arguments"]["command"], "echo </tool_call>")
        self.assertEqual(clean2, "")

    def test_streaming_agy_handles_unwrapped_bare_json_tool_call(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        fake_agy = Path(tmp) / "agy"
        chunks = ['{"name": "Read", ', '"arguments": {"file_path": "/tmp/x"}}']
        fake_agy.write_text(
            "#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\n"
            f"for c in {chunks!r}:\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'text_delta': c}}), flush=True)\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS'}}), flush=True)\n"
        )
        fake_agy.chmod(0o700)

        stack.enter_context(patch.object(bridge, "get_or_create_bridge_token", return_value="tok"))
        stack.enter_context(patch.object(bridge, "AGY_BIN", str(fake_agy)))
        stack.enter_context(patch.dict(os.environ, {
            "CLHUB_AGY_STATE_FILE": os.path.join(tmp, "quota.json"),
            "CLHUB_AGY_ACCOUNTS_DIR": os.path.join(tmp, "no-accounts"),
            "CLHUB_AGY_PREFERRED_FILE": os.path.join(tmp, "no-pref"),
            "CLHUB_FALLBACK_PROVIDER": "none",
            "CLHUB_AGY_USAGE_PROBE": "0",
        }))
        srv = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.ClagyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        stack.callback(srv.server_close)
        stack.callback(srv.shutdown)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_port}/v1/messages",
            data=json.dumps({
                "model": "gemini-4-hydrogen-medium",
                "stream": True,
                "messages": [{"role": "user", "content": "read"}],
            }).encode(),
            headers={"Authorization": "Bearer tok", "Content-Type": "application/json"},
        )
        with opener.open(req, timeout=5) as resp:
            sse = resp.read().decode("utf-8")

        self.assertIn('"type": "tool_use"', sse)
        self.assertIn('"name": "Read"', sse)
        self.assertNotIn('"type": "text_delta"', sse)

    def test_anthropic_to_openai_chat_strips_server_tools_schema_and_keeps_images(self):
        req = {
            "model": "gemini-4-hydrogen",
            "stream": True,
            "thinking": {"type": "enabled", "budget_tokens": 4096},
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe this"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
                ],
            }],
            "tools": [
                {"type": "web_search_20250305", "name": "web_search"},
                {
                    "name": "Read",
                    "description": "Read file",
                    "input_schema": {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object", "properties": {}},
                },
            ],
        }
        out = anthropic_to_openai_chat(req, "gemini-4-hydrogen", provider_id="gemini")
        self.assertEqual(out["stream_options"], {"include_usage": True})
        self.assertEqual(out["reasoning_effort"], "medium")
        self.assertEqual(len(out["tools"]), 1)
        self.assertEqual(out["tools"][0]["function"]["name"], "Read")
        self.assertNotIn("$schema", out["tools"][0]["function"]["parameters"])
        user_content = out["messages"][0]["content"]
        self.assertIsInstance(user_content, list)
        self.assertEqual(user_content[1]["type"], "image_url")
        self.assertIn("data:image/png;base64,AAAA", user_content[1]["image_url"]["url"])

    def test_openai_sse_translator_reasoning_tool_closure_usage_and_error(self):
        tr = OpenAIToAnthropicSSETranslator("msg_1", "gemini-4-hydrogen", est_input_tokens=10)
        events = list(tr.start_events())
        events.extend(tr.feed_chunk({"choices": [{"delta": {"reasoning_content": "step 1"}}]}))
        events.extend(tr.feed_chunk({"choices": [{"delta": {"reasoning": " step 2"}}]}))
        # Tool call immediately after reasoning must close thinking block cleanly!
        events.extend(tr.feed_chunk({
            "choices": [{
                "delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "Read", "arguments": '{"p":1}'}}]},
                "finish_reason": "tool_calls",
            }]
        }))
        events.extend(tr.feed_chunk({
            "choices": [],
            "usage": {"prompt_tokens": 120, "completion_tokens": 45, "prompt_tokens_details": {"cached_tokens": 80}},
        }))
        events.extend(tr.finish_events())

        types = [(name, payload.get("delta", {}).get("type") or payload.get("content_block", {}).get("type")) for name, payload in events]
        self.assertIn(("content_block_start", "thinking"), types)
        self.assertIn(("content_block_delta", "thinking_delta"), types)
        self.assertIn(("content_block_delta", "signature_delta"), types)
        self.assertIn(("content_block_start", "tool_use"), types)
        msg_delta = [p for n, p in events if n == "message_delta"][0]
        self.assertEqual(msg_delta["delta"]["stop_reason"], "tool_use")
        self.assertEqual(msg_delta["usage"]["input_tokens"], 40)
        self.assertEqual(msg_delta["usage"]["cache_read_input_tokens"], 80)
        self.assertEqual(msg_delta["usage"]["output_tokens"], 45)

        # In-stream error translation
        err_evs = tr.feed_chunk({"error": {"message": "upstream boom"}})
        self.assertEqual(err_evs[0][0], "error")
        self.assertIn("upstream boom", err_evs[0][1]["error"]["message"])

    def test_nonstream_openai_response_repairs_broken_tool_args(self):
        resp = openai_response_to_anthropic({
            "choices": [{
                "message": {
                    "reasoning_content": "thought",
                    "content": "ok",
                    "tool_calls": [{"id": "c1", "function": {"name": "Bash", "arguments": '{"cmd": "ls",}'}}],
                }
            }],
            "usage": {"prompt_tokens": 50, "completion_tokens": 12},
        }, "msg_2", "deepseek-reasoner")
        self.assertEqual(resp["stop_reason"], "tool_use")
        self.assertEqual(resp["content"][0]["type"], "thinking")
        self.assertEqual(resp["content"][2]["input"], {"cmd": "ls"})
        self.assertEqual(resp["usage"]["output_tokens"], 12)


class TestP02ScenarioRouting(unittest.TestCase):
    def setUp(self):
        self.providers = {
            "agy": {"id": "agy", "protocol": "local-process", "auth": "subscription"},
            "gemini": {"id": "gemini", "protocol": "openai-chat", "auth": "api", "default_model": "gemini-4-hydrogen", "models": ["gemini-4-hydrogen", "gemini-3.8-flash"]},
            "deepseek": {"id": "deepseek", "protocol": "anthropic", "auth": "api", "default_model": "deepseek-chat", "models": ["deepseek-chat", "deepseek-reasoner"]},
            "ollama": {"id": "ollama", "protocol": "anthropic", "auth": "local", "default_model": "qwen2.5-coder:32b"},
        }
        self.lru = SessionUsageLRU(10)

    def test_haiku_background_routes_to_deepseek_chat(self):
        req = {"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": "summarize title"}]}
        dec = route_request("agy", req, providers_by_id=self.providers, has_key=lambda p: p in ("deepseek", "gemini"), usage_lru=self.lru, config={})
        self.assertEqual(dec.scenario, "background")
        self.assertEqual(dec.provider_id, "deepseek")
        self.assertEqual(dec.model, "deepseek-chat")
        self.assertTrue(dec.overridden)

    def test_multimodal_intercepts_before_background_never_hits_deepseek(self):
        req = {
            "model": "claude-haiku-4-5",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "image", "source": {"type": "base64", "data": "abc"}}]}
                ],
            }],
        }
        self.assertTrue(request_has_multimodal(req))
        dec = route_request("agy", req, providers_by_id=self.providers, has_key=lambda p: True, usage_lru=self.lru, config={})
        self.assertEqual(dec.scenario, "image")
        self.assertNotEqual(dec.provider_id, "deepseek")
        self.assertEqual(dec.provider_id, "agy")

    def test_long_context_with_hysteresis_intercepts_before_background(self):
        self.lru.set("sess42", 110_000)
        # Current est ~25k (>20k hysteresis floor) + Haiku model -> MUST stay out of deepseek!
        req = {
            "model": "claude-haiku-4-5",
            "metadata": {"user_id": "u_session_sess42"},
            "messages": [{"role": "user", "content": "x" * 100_000}],
        }
        dec = route_request("agy", req, providers_by_id=self.providers, has_key=lambda p: True, usage_lru=self.lru, config={})
        self.assertEqual(dec.scenario, "longContext")
        self.assertEqual(dec.provider_id, "agy")

    def test_subagent_tag_extracted_and_stripped(self):
        req = {
            "model": "gemini-4-hydrogen-medium",
            "system": [{"type": "text", "text": "<CLHUB-SUBAGENT-MODEL>deepseek,deepseek-chat</CLHUB-SUBAGENT-MODEL>You are a helper."}],
            "messages": [{"role": "user", "content": "hi"}],
        }
        dec = route_request("agy", req, providers_by_id=self.providers, has_key=lambda p: True, usage_lru=self.lru, config={})
        self.assertEqual(dec.scenario, "subagent")
        self.assertEqual(dec.provider_id, "deepseek")
        self.assertEqual(dec.model, "deepseek-chat")
        self.assertNotIn("CLHUB-SUBAGENT-MODEL", dec.mutated_req_data["system"][0]["text"])


class TestP03BreakerRectifierAndFallbackChain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.breaker = CircuitBreaker(state_path=os.path.join(self.tmp.name, "breaker.json"))
        self.providers = {
            "gemini": {"id": "gemini", "protocol": "openai-chat", "auth": "api", "default_model": "gemini-4-hydrogen", "models": ["gemini-4-hydrogen", "gemini-3.8-flash"]},
            "deepseek": {"id": "deepseek", "protocol": "anthropic", "auth": "api", "default_model": "deepseek-chat", "models": ["deepseek-chat", "deepseek-reasoner"]},
            "ollama": {"id": "ollama", "protocol": "anthropic", "auth": "local", "base_url": "http://127.0.0.1:11434", "default_model": "qwen2.5-coder:32b"},
        }

    def test_circuit_breaker_error_classification_and_corrupt_recovery(self):
        self.assertEqual(classify_upstream_error(400, "bad schema"), ErrorKind.NON_RETRYABLE)
        self.assertEqual(classify_upstream_error(429, "quota"), ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(classify_upstream_error(402, "insufficient balance"), ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(classify_upstream_error(503, "unavailable"), ErrorKind.RETRYABLE)

        # Non-retryable 400 must never poison breaker
        tripped, cd = self.breaker.record_failure("gemini", ErrorKind.NON_RETRYABLE)
        self.assertFalse(tripped)
        self.assertEqual(cd, 0)
        self.assertTrue(self.breaker.evaluate("gemini")[0])

        # Quota error locks 5m -> 10m exponential backoff
        t0 = 1_000_000.0
        tripped1, cd1 = self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0)
        self.assertTrue(tripped1)
        self.assertEqual(cd1, 300)
        self.assertFalse(self.breaker.evaluate("gemini", now=t0 + 100)[0])
        # Half-open allowed after cooldown
        self.assertTrue(self.breaker.evaluate("gemini", now=t0 + 301)[0])
        # Failed probe escalates to 600s
        tripped2, cd2 = self.breaker.record_failure("gemini", ErrorKind.QUOTA_EXHAUSTED, now=t0 + 301)
        self.assertTrue(tripped2)
        self.assertEqual(cd2, 600)

        # Success clears state
        self.breaker.record_success("gemini")
        self.assertTrue(self.breaker.evaluate("gemini", now=t0 + 302)[0])

        # Corrupt JSON moves aside for forensics and fails open
        Path(self.breaker.state_path).write_text("{corrupt", encoding="utf-8")
        self.assertTrue(self.breaker.evaluate("gemini")[0])
        corrupt_files = list(Path(self.tmp.name).glob("breaker.json.corrupt.*"))
        self.assertEqual(len(corrupt_files), 1)

    def test_rectifier_strips_server_tools_and_sets_ollama_num_ctx(self):
        payload = {
            "model": "deepseek-chat",
            "tools": [
                {"type": "web_search_20250305", "name": "web_search"},
                {"name": "Bash", "input_schema": {"type": "object"}},
            ],
            "messages": [{"role": "user", "content": "hi"}],
        }
        ds_out, ds_notes = rectify_anthropic_payload(payload, "deepseek", cross_provider=True)
        self.assertIn("stripped-server-tools", ds_notes)
        self.assertEqual([t["name"] for t in ds_out["tools"]], ["Bash"])

        ol_out, ol_notes = rectify_anthropic_payload(payload, "ollama", cross_provider=True, ollama_num_ctx=32768)
        self.assertEqual(ol_out["options"]["num_ctx"], 32768)
        self.assertIn("stripped-server-tools", ol_notes)

    def test_fallback_chain_enforces_carbon_order_and_guards(self):
        # Normal small text request -> gemini (flash) -> deepseek (chat) -> ollama (32k)
        cands, _ = plan_fallback_chain(
            explicit_spec="gemini,deepseek,ollama",
            scenario="default",
            requested_model="gemini-4-hydrogen-medium",
            est_tokens=10_000,
            has_multimodal=False,
            providers_by_id=self.providers,
            has_key=lambda p: True,
            breaker=self.breaker,
            ollama_probe=lambda url: ["qwen2.5-coder:32b"],
        )
        self.assertEqual([(c.provider["id"], c.model) for c in cands], [
            ("gemini", "gemini-3.8-flash"),
            ("deepseek", "deepseek-chat"),
            ("ollama", "qwen2.5-coder:32b"),
        ])

        # Multimodal + >128K -> ONLY gemini allowed; deepseek & ollama skipped!
        cands2, skipped2 = plan_fallback_chain(
            explicit_spec="gemini,deepseek,ollama",
            scenario="think",
            requested_model="claude-opus-5-5-high",
            est_tokens=150_000,
            has_multimodal=True,
            providers_by_id=self.providers,
            has_key=lambda p: True,
            breaker=self.breaker,
            ollama_probe=lambda url: ["qwen2.5-coder:32b"],
        )
        self.assertEqual([(c.provider["id"], c.model) for c in cands2], [("gemini", "gemini-4-hydrogen")])
        self.assertTrue(any("deepseek:multimodal" in s for s in skipped2))
        self.assertTrue(any("ollama:multimodal" in s for s in skipped2))


class TestP04AgyUsageProbe(unittest.TestCase):
    def test_parse_real_agy_usage_json_and_waterline(self):
        usage = parse_usage_json("proxy warning line\n" + SAMPLE_USAGE_JSON)
        self.assertIsNotNone(usage)
        # Gemini group has 60% 5h / 40% weekly -> NOT exhausted
        ex_g, r5_g, rwk_g, _, _ = bucket_status_for_model(usage, "gemini-4-hydrogen-medium")
        self.assertFalse(ex_g)
        self.assertAlmostEqual(r5_g, 0.60)
        self.assertAlmostEqual(rwk_g, 0.40)

        # 3p group has 0% weekly -> EXHAUSTED with reset_time
        ex_c, _, rwk_c, ep_c, iso_c = bucket_status_for_model(usage, "claude-opus-5-5-medium")
        self.assertTrue(ex_c)
        self.assertEqual(rwk_c, 0.0)
        self.assertEqual(iso_c, "2026-12-02T03:29:04Z")
        self.assertIsNotNone(ep_c)

        summary = format_usage_summary(usage)
        self.assertIn("gem5h=60%", summary)
        self.assertIn("3pWk=0%", summary)

    def test_probe_account_usage_always_forces_file_storage(self):
        from clhub_bridge.agy_usage import probe_account_usage
        seen_envs = []
        def fake_run(cmd, env=None, **kwargs):
            seen_envs.append(dict(env or {}))
            return type("P", (), {"stdout": SAMPLE_USAGE_JSON, "returncode": 0})()
        orig_home = os.environ.get("HOME", "")
        with patch("clhub_bridge.agy_usage.subprocess.run", side_effect=fake_run):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
                probe_account_usage("agy", orig_home)
                probe_account_usage("agy", "/tmp/isolated-agy-account2")
        self.assertEqual(seen_envs[0].get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), "1")
        self.assertEqual(seen_envs[1].get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), "1")

    def test_probe_account_usage_surfaces_needs_auth(self):
        from clhub_bridge.agy_usage import probe_account_usage
        from clhub_bridge.agy_rotation import build_account_snapshot_entry
        import sidecar_server

        def fake_auth_run(cmd, env=None, **kwargs):
            return type(
                "P",
                (),
                {
                    "stdout": "Authentication required. Please visit the URL to log in:\nhttps://accounts.google.com/o/oauth2/auth?client_id=test",
                    "stderr": "",
                    "returncode": 1,
                },
            )()

        with patch("clhub_bridge.agy_usage.subprocess.run", side_effect=fake_auth_run):
            res = probe_account_usage("agy", "/tmp/isolated-agy")

        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("status"), "needs_auth")
        self.assertEqual(res.get("buckets"), {})
        self.assertEqual(res.get("error"), "Authentication required")

        entry = build_account_snapshot_entry(
            {"id": "default", "initialized": True, "preferred": True},
            res,
            {},
            now=2000.0,
        )
        self.assertEqual(entry["status"], "needs_auth")
        self.assertEqual(entry["error"], "Authentication required")

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            snap_file = state_dir / "usage-snapshot.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "written_at": 2000,
                        "source": "agy-usage-probe",
                        "preferred": "default",
                        "accounts": {
                            "default": entry,
                            "account2": {
                                "id": "account2",
                                "preferred": False,
                                "disabled": False,
                                "note": "",
                                "status": "ok",
                                "fetched_at": 1995,
                                "buckets": {
                                    "gemini-5h": {
                                        "group": "Gemini Models",
                                        "window": "5h",
                                        "remaining_fraction": 0.5,
                                        "disabled": False,
                                        "reset_epoch": 5000,
                                    }
                                },
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CLHUB_AGY_SNAPSHOT_FILE", None)
                os.environ.pop("CLHUB_AGY_PREFERRED_FILE", None)
                provider = sidecar_server._collect_agy_provider(state_dir)

        self.assertEqual(provider["status"], "NEEDS_AUTH")
        self.assertEqual(provider["refresh_issue"], "default 需重新登录")
        self.assertEqual(provider["observed_at"], entry["fetched_at"])
        self.assertEqual(provider["agy"]["latest_live_observed_at"], 1995.0)
        by_id = {a["id"]: a for a in provider["agy"]["accounts"]}
        self.assertEqual(by_id["default"]["status"], "NEEDS_AUTH")
        self.assertEqual(by_id["default"]["observed_at"], entry["fetched_at"])
        self.assertEqual(by_id["account2"]["status"], "LIVE")
        self.assertEqual(by_id["account2"]["observed_at"], 1995.0)

    def test_clear_quota_failure_scopes_by_account_and_usage_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            qpath = os.path.join(tmp, "quota.json")
            future = time.time() + 36000
            initial = {
                "models": {
                    "gemini-4-neon-high": {"reset_at": future},
                    "gemini-3.8-flash-high": {"reset_at": future},
                    "claude-sonnet-5-5-high": {"reset_at": future},
                },
                "accounts": {
                    "default": {
                        "gemini-4-neon-high": {"reset_at": future},
                        "gemini-3.8-flash-high": {"reset_at": future},
                        "claude-sonnet-5-5-high": {"reset_at": future},
                    },
                    "account2": {
                        "gemini-4-neon-high": {"reset_at": future},
                    },
                },
            }
            with open(qpath, "w", encoding="utf-8") as f:
                json.dump(initial, f)
            with patch.dict(os.environ, {"CLHUB_AGY_STATE_FILE": qpath}):
                cleared = bridge.clear_quota_failure(
                    "default", model="gemini-4-neon-high", usage_group="gemini"
                )
                self.assertEqual(sorted(cleared), ["gemini-3.8-flash-high", "gemini-4-neon-high"])
                self.assertIsNone(bridge.cached_quota_failure("gemini-4-neon-high", "default"))
                self.assertIsNone(bridge.cached_quota_failure("gemini-3.8-flash-high", "default"))
                self.assertIsNotNone(bridge.cached_quota_failure("claude-sonnet-5-5-high", "default"))
                self.assertIsNotNone(bridge.cached_quota_failure("gemini-4-neon-high", "account2"))

    def test_stale_cooldown_cleared_only_when_newer_live_usage_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            qpath = os.path.join(tmp, "quota.json")
            now = time.time()
            future = now + 72000

            def run_reconcile(recorded_at, usage_doc):
                with open(qpath, "w", encoding="utf-8") as f:
                    json.dump({
                        "models": {
                            "gemini-4-neon-high": {"reset_at": future, "recorded_at": recorded_at},
                            "claude-sonnet-5-5-high": {"reset_at": future, "recorded_at": recorded_at},
                        },
                        "accounts": {
                            "default": {
                                "gemini-4-neon-high": {"reset_at": future, "recorded_at": recorded_at},
                                "claude-sonnet-5-5-high": {"reset_at": future, "recorded_at": recorded_at},
                            },
                        },
                    }, f)

                sent_errors = []
                called_agy = []

                class DummyHandler(bridge.ClagyHandler):
                    def __init__(self):
                        self.headers = {}
                        self.wfile = None
                    def log_message(self, *args):
                        pass
                    def send_error_json(self, status, err_type, msg, retry_after=None, should_retry=False):
                        sent_errors.append((status, msg))
                    def dispatch_fallback_chain(self, *args, **kwargs):
                        return False, ["fallback-disabled"]
                    def _handle_agy_attempt(self, req_data, agy_model, requested_model, prompt, msg_id, stream, account, has_next_account, **kwargs):
                        called_agy.append((account["id"], agy_model))
                        return True

                h = DummyHandler()
                with patch.dict(os.environ, {
                    "CLHUB_AGY_STATE_FILE": qpath,
                    "CLHUB_AGY_USAGE_PROBE": "1",
                }), \
                    patch.object(bridge, "get_agy_accounts", return_value=[{"id": "default", "home": tmp}]), \
                    patch.object(bridge, "read_preferred_agy_account", return_value="default"), \
                    patch.object(bridge, "get_cached_or_probe_usage", return_value=usage_doc), \
                    patch.object(bridge, "should_use_warm_pool", return_value=False):
                    h.handle_agy({
                        "model": "gemini-4-neon-high",
                        "stream": False,
                        "messages": [{"role": "user", "content": "hi"}],
                    })
                    still_blocked = bridge.cached_quota_failure("gemini-4-neon-high", "default")
                    claude_blocked = bridge.cached_quota_failure("claude-sonnet-5-5-high", "default")
                return sent_errors, called_agy, still_blocked, claude_blocked

            recovered_usage = {
                "fetched_at": now - 10,
                "buckets": {
                    "gemini-5h": {"remaining_fraction": 0.97, "disabled": False, "reset_time": None, "reset_epoch": None},
                    "gemini-weekly": {"remaining_fraction": 0.985, "disabled": False, "reset_time": None, "reset_epoch": None},
                },
            }
            # 1) Stale cooldown (recorded 1h ago) + newer recovered usage -> clears & succeeds
            errs, ok, still_blocked, claude_blocked = run_reconcile(now - 3600, recovered_usage)
            self.assertEqual(errs, [])
            self.assertEqual(ok, [("default", "gemini-4-neon-high")])
            self.assertIsNone(still_blocked)
            self.assertIsNotNone(claude_blocked)

            # 2) Fresh cooldown (recorded AFTER cached usage) -> must stay blocked
            errs, ok, still_blocked, _ = run_reconcile(now, recovered_usage)
            self.assertEqual(len(errs), 1)
            self.assertEqual(errs[0][0], 429)
            self.assertEqual(ok, [])
            self.assertIsNotNone(still_blocked)

            # 3) Live usage still exhausted -> must stay blocked
            exhausted_usage = {
                "fetched_at": now - 10,
                "buckets": {
                    "gemini-5h": {"remaining_fraction": 1.0, "disabled": False, "reset_time": None, "reset_epoch": None},
                    "gemini-weekly": {"remaining_fraction": 0.005, "disabled": False, "reset_time": "2026-12-03T07:57:53Z", "reset_epoch": future},
                },
            }
            errs, ok, still_blocked, _ = run_reconcile(now - 3600, exhausted_usage)
            self.assertEqual(len(errs), 1)
            self.assertEqual(errs[0][0], 429)
            self.assertIsNotNone(still_blocked)

            # 4) Live usage unavailable (None) -> fail-safe, must stay blocked
            errs, ok, still_blocked, _ = run_reconcile(now - 3600, None)
            self.assertEqual(len(errs), 1)
            self.assertEqual(errs[0][0], 429)
            self.assertIsNotNone(still_blocked)


class TestLiveLoopbackMultiHopFailover(unittest.TestCase):
    def test_gemini_429_hops_to_deepseek_with_server_tools_stripped(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        seen_deepseek = []

        class FakeGemini429(BaseHTTPRequestHandler):
            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"RESOURCE_EXHAUSTED"}}')
            def log_message(self, *a):
                pass

        class FakeDeepSeekOK(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw)
                seen_deepseek.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "id": "msg_ds", "type": "message", "role": "assistant", "model": body["model"],
                    "content": [{"type": "text", "text": "MULTI_HOP_OK"}],
                    "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 3},
                }).encode())
            def log_message(self, *a):
                pass

        gem_srv = HTTPServer(("127.0.0.1", 0), FakeGemini429)
        ds_srv = HTTPServer(("127.0.0.1", 0), FakeDeepSeekOK)
        for srv in (gem_srv, ds_srv):
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            stack.callback(srv.server_close)
            stack.callback(srv.shutdown)

        fake_providers = {
            "gemini": {"id": "gemini", "name": "Gemini", "protocol": "openai-chat", "auth": "api",
                       "base_url": f"http://127.0.0.1:{gem_srv.server_port}", "default_model": "gemini-4-hydrogen",
                       "models": ["gemini-4-hydrogen", "gemini-3.8-flash"]},
            "deepseek": {"id": "deepseek", "name": "DeepSeek", "protocol": "anthropic", "auth": "api",
                         "base_url": f"http://127.0.0.1:{ds_srv.server_port}", "default_model": "deepseek-chat",
                         "models": ["deepseek-chat", "deepseek-reasoner"]},
        }
        breaker_file = os.path.join(tmp, "breaker.json")
        stack.enter_context(patch.object(bridge, "get_or_create_bridge_token", return_value="tok"))
        stack.enter_context(patch.object(bridge, "get_provider", side_effect=lambda p: fake_providers.get(p)))
        stack.enter_context(patch.object(bridge, "get_provider_key", return_value="fake-key"))
        stack.enter_context(patch.object(bridge, "cached_quota_failure", return_value=bridge.AgyFailure(429, "agy quota", retry_after=1800, hard_quota=True)))
        stack.enter_context(patch.dict(os.environ, {
            "CLHUB_FALLBACK_PROVIDER": "gemini,deepseek",
            "CLHUB_BREAKER_STATE_FILE": breaker_file,
            "CLHUB_AGY_USAGE_PROBE": "0",
        }))

        bridge_srv = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.ClagyHandler)
        bt = threading.Thread(target=bridge_srv.serve_forever, daemon=True)
        bt.start()
        stack.callback(bridge_srv.server_close)
        stack.callback(bridge_srv.shutdown)

        payload = {
            "model": "gemini-4-hydrogen-medium",
            "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {"type": "web_search_20250305", "name": "web_search"},
                {"name": "Read", "input_schema": {"type": "object"}},
            ],
        }
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{bridge_srv.server_port}/v1/messages",
            data=json.dumps(payload).encode(),
            headers={"Authorization": "Bearer tok", "Content-Type": "application/json"},
        )
        with opener.open(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("x-clhub-routed-provider"), "deepseek")
            body = json.loads(resp.read().decode())
            self.assertEqual(body["content"][0]["text"], "MULTI_HOP_OK")

        # Verify server tool was stripped before hitting DeepSeek and Gemini breaker tripped
        self.assertEqual(len(seen_deepseek), 1)
        self.assertEqual([t["name"] for t in seen_deepseek[0]["tools"]], ["Read"])
        self.assertFalse(CircuitBreaker(state_path=breaker_file).evaluate("gemini")[0])


class TestTelemetryAndCanonicalTools(unittest.TestCase):
    def test_canonicalize_tools_sorts_deterministically_and_migrates_cache_control(self):
        from clhub_bridge.transformers import canonicalize_tools

        raw = [
            {"name": "Write", "input_schema": {"type": "object"}},
            {"type": "web_search_20250305"},
            {"name": "Bash", "input_schema": {"type": "object"}, "cache_control": {"type": "ephemeral"}},
        ]
        orig_snapshot = json.dumps(raw)
        canon = canonicalize_tools(raw)
        # Caller input must not be mutated
        self.assertEqual(json.dumps(raw), orig_snapshot)
        # Built-in tool without 'name' sorts deterministically and cache_control moves to sorted tail tool
        self.assertEqual([t.get("name") or t.get("type") for t in canon], ["Bash", "Write", "web_search_20250305"])
        self.assertNotIn("cache_control", canon[0])
        self.assertEqual(canon[-1]["cache_control"], {"type": "ephemeral"})

        # Digest must match regardless of original tool order
        d1 = bridge._canonical_tools_digest([
            {"name": "Read", "input_schema": {"type": "object"}},
            {"name": "Bash", "input_schema": {"type": "object"}},
        ])
        d2 = bridge._canonical_tools_digest([
            {"name": "Bash", "input_schema": {"type": "object"}},
            {"name": "Read", "input_schema": {"type": "object"}},
        ])
        self.assertEqual(d1, d2)

    def test_anthropic_sse_usage_tap_handles_split_chunks_and_cumulative_output(self):
        from clhub_bridge.telemetry import AnthropicSSEUsageTap

        tap = AnthropicSSEUsageTap()
        chunk1 = b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":120,'
        chunk2 = b'"cache_read_input_tokens":800,"cache_creation_input_tokens":40,"output_tokens":0}}}\n\n'
        chunk3 = b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\n'
        chunk4 = b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":18}}\n'
        for ch in (chunk1, chunk2, chunk3, chunk4):
            tap.feed(ch)
        in_tok, cache_read, cache_create, out_tok = tap.finish()
        self.assertEqual(in_tok, 120)
        self.assertEqual(cache_read, 800)
        self.assertEqual(cache_create, 40)
        # output_tokens is cumulative in message_delta, must be overwritten (18), NOT summed (23)
        self.assertEqual(out_tok, 18)

    def test_streaming_deepseek_fallback_vs_background_telemetry_and_paid_alert(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        bridge.TELEMETRY.reset()

        class FakeDeepSeekSSE(BaseHTTPRequestHandler):
            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = (
                    b'event: message_start\n'
                    b'data: {"type":"message_start","message":{"id":"m1","role":"assistant","usage":{"input_tokens":10,"cache_read_input_tokens":90,"output_tokens":0}}}\n\n'
                    b'event: content_block_start\n'
                    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                    b'event: content_block_delta\n'
                    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}\n\n'
                    b'event: message_delta\n'
                    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}\n\n'
                    b'event: message_stop\n'
                    b'data: {"type":"message_stop"}\n\n'
                )
                self.wfile.write(events)
            def log_message(self, *a):
                pass

        ds_srv = HTTPServer(("127.0.0.1", 0), FakeDeepSeekSSE)
        dt = threading.Thread(target=ds_srv.serve_forever, daemon=True)
        dt.start()
        stack.callback(ds_srv.server_close)
        stack.callback(ds_srv.shutdown)

        fake_providers = {
            "agy": {"id": "agy", "name": "AGY", "protocol": "local-process", "auth": "subscription"},
            "deepseek": {
                "id": "deepseek", "name": "DeepSeek", "protocol": "anthropic", "auth": "api",
                "base_url": f"http://127.0.0.1:{ds_srv.server_port}",
                "default_model": "deepseek-chat", "models": ["deepseek-chat"],
            },
        }
        breaker_file = os.path.join(tmp, "breaker.json")
        stack.enter_context(patch.object(bridge, "get_or_create_bridge_token", return_value="tok"))
        stack.enter_context(patch.object(bridge, "get_provider", side_effect=lambda p: fake_providers.get(p)))
        stack.enter_context(patch.object(bridge, "get_provider_key", return_value="fake-key"))
        stack.enter_context(patch.dict(os.environ, {
            "CLHUB_FALLBACK_PROVIDER": "deepseek",
            "CLHUB_BREAKER_STATE_FILE": breaker_file,
            "CLHUB_AGY_USAGE_PROBE": "0",
            "CLHUB_SMART_ROUTING": "1",
        }))

        bridge_srv = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.ClagyHandler)
        bt = threading.Thread(target=bridge_srv.serve_forever, daemon=True)
        bt.start()
        stack.callback(bridge_srv.server_close)
        stack.callback(bridge_srv.shutdown)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        # 1) Normal background route -> deepseek should NOT increment paid_fallbacks
        req_bg = urllib.request.Request(
            f"http://127.0.0.1:{bridge_srv.server_port}/v1/messages",
            data=json.dumps({
                "model": "claude-haiku-4-5",
                "stream": True,
                "messages": [{"role": "user", "content": "title"}],
            }).encode(),
            headers={"Authorization": "Bearer tok", "Content-Type": "application/json"},
        )
        with opener.open(req_bg, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            _ = resp.read()

        snap1 = bridge.TELEMETRY.snapshot()
        self.assertEqual(snap1["paid_fallbacks"], 0)
        bg_bucket = snap1["buckets"]["background:deepseek:deepseek-chat"]
        self.assertEqual(bg_bucket["input_tokens"], 10)
        self.assertEqual(bg_bucket["cache_read_tokens"], 90)
        self.assertEqual(bg_bucket["output_tokens"], 7)
        self.assertAlmostEqual(bg_bucket["cache_hit_rate"], 0.9)

        # 2) AGY cooled down -> fallback chain hits deepseek -> MUST increment paid_fallbacks
        with patch.object(bridge, "cached_quota_failure", return_value=bridge.AgyFailure(429, "agy quota", retry_after=1800, hard_quota=True)):
            req_fb = urllib.request.Request(
                f"http://127.0.0.1:{bridge_srv.server_port}/v1/messages",
                data=json.dumps({
                    "model": "gemini-4-hydrogen-medium",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode(),
                headers={"Authorization": "Bearer tok", "Content-Type": "application/json"},
            )
            with opener.open(req_fb, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                _ = resp.read()

        snap2 = bridge.TELEMETRY.snapshot()
        self.assertEqual(snap2["paid_fallbacks"], 1)
        self.assertIn("default:deepseek:deepseek-chat", snap2["buckets"])


if __name__ == "__main__":
    unittest.main()

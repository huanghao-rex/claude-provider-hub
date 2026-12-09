"""Regression tests for Phase 1 multi-protocol ingress & all-traffic-through-kernel."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from unittest import mock

import bridge
from clhub_bridge.ingress import (
    AnthropicToOpenAIChatSSETranslator,
    AnthropicToOpenAIResponsesSSETranslator,
    anthropic_to_openai_chat_response,
    anthropic_to_openai_responses_response,
    normalize_model_name,
    openai_chat_to_anthropic,
    openai_responses_to_anthropic,
    parse_ingress_route,
)


class _DummyUpstreamResp:
    def __init__(self, body_bytes: bytes) -> None:
        self._body = body_bytes
        self._buf = io.BytesIO(body_bytes)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def readline(self) -> bytes:
        return self._buf.readline()

    def __iter__(self):
        return iter(self._buf)

    def __enter__(self) -> "_DummyUpstreamResp":
        return self

    def __exit__(self, *args) -> bool:
        return False


class _FakeHandler(bridge.ClagyHandler):
    """In-memory ClagyHandler harness (no socket bind required)."""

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


class TestMultiProtocolIngress(unittest.TestCase):
    def test_parse_ingress_route_and_model_normalization(self) -> None:
        self.assertEqual(parse_ingress_route("/v1/messages"), (None, "anthropic_messages"))
        self.assertEqual(parse_ingress_route("/v1/chat/completions"), (None, "openai_chat"))
        self.assertEqual(parse_ingress_route("/v1/responses"), (None, "openai_responses"))
        self.assertEqual(parse_ingress_route("/providers/deepseek/v1/messages"), ("deepseek", "anthropic_messages"))
        self.assertEqual(parse_ingress_route("/providers/deepseek/v1/chat/completions"), ("deepseek", "openai_chat"))
        self.assertEqual(parse_ingress_route("/providers/qwen/v1/responses"), ("qwen", "openai_responses"))
        self.assertEqual(parse_ingress_route("/providers/agy/v1/messages/count_tokens"), ("agy", "count_tokens"))
        self.assertEqual(parse_ingress_route("/unknown"), (None, None))

        self.assertEqual(normalize_model_name("deepseek-chat[1m]"), "deepseek-chat")
        self.assertEqual(normalize_model_name("qwen3-max[200k]"), "qwen3-max")
        self.assertEqual(normalize_model_name("gemini-4-hydrogen-medium"), "gemini-4-hydrogen-medium")

    def test_openai_chat_to_anthropic_and_back(self) -> None:
        oai_req = {
            "model": "deepseek-chat[1m]",
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Check git status"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "run_cmd", "arguments": '{"cmd":"git status"}'}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "clean"},
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "run_cmd",
                        "description": "Run shell",
                        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                    },
                }
            ],
            "max_completion_tokens": 512,
        }
        anth = openai_chat_to_anthropic(oai_req)
        self.assertEqual(anth["model"], "deepseek-chat")
        self.assertEqual(anth["system"], "Be concise.")
        self.assertEqual(anth["max_tokens"], 512)
        self.assertEqual(len(anth["tools"]), 1)
        self.assertEqual(anth["tools"][0]["name"], "run_cmd")
        self.assertEqual(anth["messages"][1]["content"][0]["type"], "tool_use")
        self.assertEqual(anth["messages"][2]["content"][0]["type"], "tool_result")

        anth_resp = {
            "id": "msg_1",
            "model": "deepseek-chat",
            "content": [
                {"type": "text", "text": "All clean."},
                {"type": "tool_use", "id": "toolu_1", "name": "run_cmd", "input": {"cmd": "pwd"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 20, "cache_read_input_tokens": 5, "output_tokens": 12},
        }
        oai_resp = anthropic_to_openai_chat_response(anth_resp)
        self.assertEqual(oai_resp["object"], "chat.completion")
        self.assertEqual(oai_resp["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(oai_resp["choices"][0]["message"]["content"], "All clean.")
        self.assertEqual(oai_resp["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "run_cmd")
        self.assertEqual(oai_resp["usage"]["prompt_tokens"], 25)
        self.assertEqual(oai_resp["usage"]["completion_tokens"], 12)

    def test_openai_responses_to_anthropic_and_back(self) -> None:
        resp_req = {
            "model": "deepseek-chat",
            "instructions": "You are a reviewer.",
            "input": [
                {"role": "user", "content": "Review diff"},
                {"type": "function_call", "call_id": "fc_1", "name": "read_diff", "arguments": '{"path":"a.py"}'},
                {"type": "function_call_output", "call_id": "fc_1", "output": "+ok"},
            ],
            "max_output_tokens": 256,
        }
        anth = openai_responses_to_anthropic(resp_req)
        self.assertEqual(anth["system"], "You are a reviewer.")
        self.assertEqual(anth["max_tokens"], 256)
        self.assertEqual(anth["messages"][1]["content"][0]["name"], "read_diff")
        self.assertEqual(anth["messages"][2]["content"][0]["type"], "tool_result")

        anth_resp = {
            "id": "msg_2",
            "model": "deepseek-chat",
            "content": [{"type": "text", "text": "LGTM"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 4},
        }
        oai_resp = anthropic_to_openai_responses_response(anth_resp)
        self.assertEqual(oai_resp["object"], "response")
        self.assertEqual(oai_resp["status"], "completed")
        self.assertEqual(oai_resp["output_text"], "LGTM")
        self.assertEqual(oai_resp["usage"]["total_tokens"], 14)

    def test_sse_translators_chat_and_responses(self) -> None:
        events = [
            ("message_start", {"type": "message_start", "message": {"model": "deepseek-chat", "usage": {"input_tokens": 11}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello "}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "world"}}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}),
            ("message_stop", {"type": "message_stop"}),
        ]

        chat_tr = AnthropicToOpenAIChatSSETranslator("deepseek-chat")
        chat_wire = b"".join(chunk for ev, data in events for chunk in chat_tr.feed_event(ev, data))
        chat_txt = chat_wire.decode("utf-8")
        self.assertIn('"object": "chat.completion.chunk"', chat_txt)
        self.assertIn('"content": "Hello "', chat_txt)
        self.assertIn('"content": "world"', chat_txt)
        self.assertIn("data: [DONE]", chat_txt)

        resp_tr = AnthropicToOpenAIResponsesSSETranslator("deepseek-chat")
        resp_wire = b"".join(chunk for ev, data in events for chunk in resp_tr.feed_event(ev, data))
        resp_txt = resp_wire.decode("utf-8")
        self.assertIn("event: response.created", resp_txt)
        self.assertIn("event: response.output_text.delta", resp_txt)
        self.assertIn("event: response.completed", resp_txt)
        self.assertIn('"output_text": "Hello world"', resp_txt)

    def test_handler_all_traffic_through_kernel_for_anthropic_provider(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            breaker_file = f"{td}/breaker.json"
            fake_upstream = json.dumps({
                "id": "msg_ds_1",
                "type": "message",
                "role": "assistant",
                "model": "deepseek-chat",
                "content": [{"type": "text", "text": "KERNEL_OK"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 8, "output_tokens": 3},
            }).encode("utf-8")

            captured_payloads = []

            class _FakeOpener:
                def open(self, req, timeout=120):
                    captured_payloads.append(json.loads(req.data.decode("utf-8")))
                    return _DummyUpstreamResp(fake_upstream)

            ds_provider = {
                "id": "deepseek",
                "name": "DeepSeek",
                "protocol": "anthropic",
                "auth": "api",
                "base_url": "https://api.deepseek.com/anthropic",
                "default_model": "deepseek-chat",
                "models": ["deepseek-chat", "deepseek-reasoner"],
            }

            with (
                mock.patch.object(bridge, "is_client_disconnected", return_value=False),
                mock.patch.object(bridge, "get_or_create_bridge_token", return_value="local_tok_abc123456789"),
                mock.patch.object(bridge, "get_provider", return_value=ds_provider),
                mock.patch.object(bridge, "get_provider_key", return_value="ds_key_123"),
                mock.patch.dict("os.environ", {"CLHUB_BREAKER_STATE_FILE": breaker_file}),
                mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            ):
                # 1. Anthropic /v1/messages with [1m] suffix -> normalized to deepseek-chat
                h1 = _FakeHandler(
                    "/providers/deepseek/v1/messages",
                    {"Host": "127.0.0.1:58488", "Authorization": "Bearer local_tok_abc123456789"},
                    {"model": "deepseek-chat[1m]", "messages": [{"role": "user", "content": "hi"}]},
                )
                h1.do_POST()
                self.assertEqual(h1.status_code, 200)
                self.assertEqual(captured_payloads[-1]["model"], "deepseek-chat")
                self.assertEqual(json.loads(h1.wfile.getvalue())["content"][0]["text"], "KERNEL_OK")

                # 2. OpenAI /v1/chat/completions -> routed through DeepSeek and translated back
                h2 = _FakeHandler(
                    "/providers/deepseek/v1/chat/completions",
                    {"Host": "127.0.0.1:58488", "Authorization": "Bearer local_tok_abc123456789"},
                    {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
                )
                h2.do_POST()
                self.assertEqual(h2.status_code, 200)
                oai_chat_out = json.loads(h2.wfile.getvalue())
                self.assertEqual(oai_chat_out["object"], "chat.completion")
                self.assertEqual(oai_chat_out["choices"][0]["message"]["content"], "KERNEL_OK")

                # 3. OpenAI /v1/responses -> routed through DeepSeek and translated back
                h3 = _FakeHandler(
                    "/providers/deepseek/v1/responses",
                    {"Host": "127.0.0.1:58488", "Authorization": "Bearer local_tok_abc123456789"},
                    {"model": "deepseek-chat", "input": "hi"},
                )
                h3.do_POST()
                self.assertEqual(h3.status_code, 200)
                oai_resp_out = json.loads(h3.wfile.getvalue())
                self.assertEqual(oai_resp_out["object"], "response")
                self.assertEqual(oai_resp_out["output_text"], "KERNEL_OK")


if __name__ == "__main__":
    unittest.main()

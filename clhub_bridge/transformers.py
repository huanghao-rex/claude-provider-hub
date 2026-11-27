"""Zero-dependency transformers, token estimation, multimodal detection, and cross-provider rectifiers."""

from __future__ import annotations

import copy
import json
import math
import re
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .tool_args import repair_tool_json


_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")
_SERVER_TOOL_TYPE_PREFIXES = (
    "web_search",
    "code_execution",
    "computer_",
    "text_editor_",
    "bash_",
)


def estimate_tokens(text: Any) -> int:
    """Zero-dependency CJK-aware token estimator (ported from CCR token-speed)."""
    if not text:
        return 0
    s = text if isinstance(text, str) else str(text)
    if not s:
        return 0
    cjk_count = len(_CJK_RE.findall(s))
    other_count = max(0, len(s) - cjk_count)
    return max(1, int(math.ceil(cjk_count / 1.5 + other_count / 4.0)))


def _walk_content_tokens(content: Any) -> int:
    if isinstance(content, str):
        return estimate_tokens(content)
    if not isinstance(content, list):
        return estimate_tokens(content)
    total = 0
    for block in content:
        if isinstance(block, str):
            total += estimate_tokens(block)
            continue
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            total += estimate_tokens(block.get("text", ""))
        elif btype == "thinking":
            total += estimate_tokens(block.get("thinking", ""))
        elif btype == "tool_use":
            total += estimate_tokens(block.get("name", ""))
            total += estimate_tokens(json.dumps(block.get("input", {}), ensure_ascii=False))
        elif btype == "tool_result":
            total += _walk_content_tokens(block.get("content", ""))
        elif btype in ("image", "document"):
            # Vision/PDF blocks consume substantial token budget (~1500 tokens each)
            total += 1500
    return total


def estimate_request_tokens(req_data: Dict[str, Any]) -> int:
    """Estimate total input tokens across system, messages, and tools."""
    total = 0
    system = req_data.get("system")
    if isinstance(system, str):
        total += estimate_tokens(system)
    elif isinstance(system, list):
        total += _walk_content_tokens(system)

    for msg in req_data.get("messages", []) or []:
        if isinstance(msg, dict):
            total += _walk_content_tokens(msg.get("content", ""))

    for tool in req_data.get("tools", []) or []:
        if isinstance(tool, dict):
            total += estimate_tokens(tool.get("name", ""))
            total += estimate_tokens(tool.get("description", ""))
            schema = tool.get("input_schema")
            if schema:
                total += estimate_tokens(json.dumps(schema, ensure_ascii=False))
    return max(1, total)


def _content_has_multimodal(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in ("image", "document"):
            return True
        if btype == "tool_result" and _content_has_multimodal(block.get("content")):
            return True
    return False


def request_has_multimodal(req_data: Dict[str, Any]) -> bool:
    """Return True if any message contains image or PDF/document blocks (top-level or nested)."""
    for msg in req_data.get("messages", []) or []:
        if isinstance(msg, dict) and _content_has_multimodal(msg.get("content")):
            return True
    return False


def request_has_web_search_tool(req_data: Dict[str, Any]) -> bool:
    for tool in req_data.get("tools", []) or []:
        if isinstance(tool, dict):
            ttype = str(tool.get("type") or "")
            if ttype.startswith("web_search"):
                return True
    return False


def is_server_builtin_tool(tool: Any) -> bool:
    if not isinstance(tool, dict):
        return False
    ttype = str(tool.get("type") or "")
    if not ttype or ttype == "custom":
        return False
    if any(ttype.startswith(p) for p in _SERVER_TOOL_TYPE_PREFIXES):
        return True
    # Any typed non-custom server tool lacking a function input_schema
    if "input_schema" not in tool and not tool.get("function"):
        return True
    return False


def strip_server_tools(tools: Any) -> List[Dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    return [t for t in tools if isinstance(t, dict) and not is_server_builtin_tool(t)]


def strip_cache_control(obj: Any) -> Any:
    """Recursively remove Anthropic cache_control fields for providers that reject them."""
    if isinstance(obj, dict):
        return {k: strip_cache_control(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [strip_cache_control(item) for item in obj]
    return obj


def _tool_sort_key(tool: Any) -> Tuple[str, str]:
    if not isinstance(tool, dict):
        return ("", str(tool))
    fn = tool.get("function")
    fn_name = fn.get("name") if isinstance(fn, dict) else None
    name = tool.get("name") or fn_name or tool.get("type") or ""
    return (str(name), json.dumps(tool, sort_keys=True, ensure_ascii=False))


def canonicalize_tools(tools: Any) -> Any:
    """Return a deterministically sorted copy of tools without mutating caller inputs.

    If any tool carried a `cache_control` breakpoint, preserve it on the sorted tail tool
    so re-ordering never leaves trailing tools outside the explicit cache boundary.
    """
    if not isinstance(tools, list) or not tools:
        return tools
    last_cc = None
    cleaned: List[Any] = []
    for item in tools:
        if isinstance(item, dict):
            if "cache_control" in item:
                last_cc = copy.deepcopy(item["cache_control"])
                copied = {k: v for k, v in item.items() if k != "cache_control"}
            else:
                copied = dict(item)
            cleaned.append(copied)
        else:
            cleaned.append(item)
    sorted_tools = sorted(cleaned, key=_tool_sort_key)
    if last_cc is not None and isinstance(sorted_tools[-1], dict):
        sorted_tools[-1] = dict(sorted_tools[-1], cache_control=last_cc)
    return sorted_tools


def cleanup_tool_schema(schema: Any) -> Any:
    """Clean JSON Schema nodes for strict OpenAI-compat / Gemini endpoints (strips $schema)."""
    if isinstance(schema, dict):
        cleaned = {}
        for k, v in schema.items():
            if k == "$schema":
                continue
            cleaned[k] = cleanup_tool_schema(v)
        return cleaned
    if isinstance(schema, list):
        return [cleanup_tool_schema(item) for item in schema]
    return schema


def rectify_anthropic_payload(
    payload: Dict[str, Any],
    target_provider_id: str,
    *,
    cross_provider: bool = False,
    ollama_num_ctx: Optional[int] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Apply Gemini 4 Carbon's mandatory pre-forward Rectifier rules.

    - Strips Anthropic server-side built-in tools (e.g. web_search_*) for deepseek/ollama/openai-chat
      so failover never crashes with HTTP 400.
    - On cross-provider failover, strips foreign opaque thinking/redacted_thinking signatures
      and non-portable cache_control markers.
    - For ollama, enforces explicit options.num_ctx (capped at 32768) to prevent silent 4K truncation.
    """
    out = copy.deepcopy(payload)
    notes: List[str] = []

    if target_provider_id in ("deepseek", "ollama") or cross_provider:
        if "tools" in out and isinstance(out["tools"], list):
            filtered = strip_server_tools(out["tools"])
            if len(filtered) != len(out["tools"]):
                notes.append("stripped-server-tools")
                if filtered:
                    out["tools"] = filtered
                else:
                    out.pop("tools", None)

    if isinstance(out.get("tools"), list):
        out["tools"] = canonicalize_tools(out["tools"])

    if cross_provider:
        # Strip redacted_thinking everywhere; for non-DeepSeek targets, also strip opaque foreign
        # thinking blocks. For DeepSeek, preserve message history intact so deepseek_needs_non_thinking_history
        # can disable thinking cleanly without mutating user-visible/historical assistant turns.
        strip_all_thinking = target_provider_id != "deepseek"
        new_messages = []
        stripped_thinking = False
        for msg in out.get("messages", []) or []:
            if not isinstance(msg, dict):
                new_messages.append(msg)
                continue
            if msg.get("role") == "assistant" and isinstance(msg.get("content"), list):
                kept = []
                for blk in msg["content"]:
                    if isinstance(blk, dict):
                        btype = blk.get("type")
                        if btype == "redacted_thinking" or (strip_all_thinking and btype == "thinking"):
                            stripped_thinking = True
                            continue
                    kept.append(blk)
                if not kept:
                    kept = [{"type": "text", "text": " "}]
                msg = dict(msg, content=kept)
            new_messages.append(msg)
        if stripped_thinking:
            out["messages"] = new_messages
            notes.append("stripped-foreign-thinking")

    if target_provider_id in ("ollama", "gemini", "grok", "qwen", "mimo"):
        out = strip_cache_control(out)

    if target_provider_id == "ollama":
        ctx = min(max(4096, int(ollama_num_ctx or 32768)), 32768)
        opts = dict(out.get("options") or {})
        opts["num_ctx"] = ctx
        out["options"] = opts
        notes.append(f"ollama-num-ctx={ctx}")

    return out, notes


def _map_thinking_to_reasoning_effort(thinking: Any) -> Optional[str]:
    if not isinstance(thinking, dict):
        return None
    ttype = thinking.get("type")
    if ttype == "disabled":
        return None
    budget = thinking.get("budget_tokens")
    if isinstance(budget, int):
        if budget <= 0:
            return None
        if budget <= 1024:
            return "low"
        if budget <= 8192:
            return "medium"
        return "high"
    return "medium" if ttype == "enabled" else None


def anthropic_to_openai_chat(
    anthropic_body: Dict[str, Any],
    default_model: str,
    provider_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Convert Anthropic Messages payload to OpenAI Chat Completions payload with P0-1 fixes.

    - Supports multimodal image blocks (for Gemini API fallback).
    - Strips Anthropic server-side built-in tools (web_search_*) and $schema keys.
    - Injects stream_options: {include_usage: True} when streaming.
    - Maps Anthropic thinking config to reasoning_effort when applicable.
    """
    messages: List[Dict[str, Any]] = []
    sys_prompt = anthropic_body.get("system")
    if sys_prompt:
        if isinstance(sys_prompt, list):
            sys_text = "\n".join(b.get("text", "") for b in sys_prompt if isinstance(b, dict) and b.get("text"))
        else:
            sys_text = str(sys_prompt)
        if sys_text:
            messages.append({"role": "system", "content": sys_text})

    for msg in anthropic_body.get("messages", []) or []:
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue

        text_blocks: List[str] = []
        multimodal_parts: List[Dict[str, Any]] = []
        has_images = False
        tool_calls: List[Dict[str, Any]] = []
        tool_results: List[Dict[str, Any]] = []

        for b in content:
            if not isinstance(b, dict):
                continue
            b_type = b.get("type")
            if b_type == "text":
                t = b.get("text", "")
                text_blocks.append(t)
                multimodal_parts.append({"type": "text", "text": t})
            elif b_type == "image":
                src = b.get("source") or {}
                if src.get("type") == "base64" and src.get("data"):
                    media_type = src.get("media_type") or "image/png"
                    multimodal_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{media_type};base64,{src['data']}"},
                    })
                    has_images = True
                elif src.get("type") == "url" and src.get("url"):
                    multimodal_parts.append({
                        "type": "image_url",
                        "image_url": {"url": src["url"]},
                    })
                    has_images = True
            elif b_type == "tool_use":
                tool_calls.append({
                    "id": b.get("id") or f"call_{uuid.uuid4().hex[:16]}",
                    "type": "function",
                    "function": {
                        "name": b.get("name"),
                        "arguments": json.dumps(b.get("input", {}), ensure_ascii=False),
                    },
                })
            elif b_type == "tool_result":
                content_val = b.get("content", "")
                if isinstance(content_val, list):
                    content_val = "\n".join(
                        item.get("text", "") for item in content_val if isinstance(item, dict) and item.get("text")
                    )
                tool_results.append({
                    "role": "tool",
                    "tool_call_id": b.get("tool_use_id", ""),
                    "content": str(content_val),
                })

        if role == "assistant":
            m: Dict[str, Any] = {"role": "assistant"}
            text = "\n".join(text_blocks).strip()
            m["content"] = text if text else None
            if tool_calls:
                m["tool_calls"] = tool_calls
            messages.append(m)
        elif role == "user":
            for tr in tool_results:
                messages.append(tr)
            if has_images:
                messages.append({"role": "user", "content": multimodal_parts})
            elif text_blocks:
                messages.append({"role": "user", "content": "\n".join(text_blocks)})

    tools = []
    for t in strip_server_tools(canonicalize_tools(anthropic_body.get("tools", []))):
        name = t.get("name")
        if not name:
            continue
        tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": t.get("description", ""),
                "parameters": cleanup_tool_schema(t.get("input_schema", {})),
            },
        })

    stream = bool(anthropic_body.get("stream", True))
    payload: Dict[str, Any] = {
        "model": default_model,
        "messages": messages,
        "stream": stream,
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = tools
    if "max_tokens" in anthropic_body:
        payload["max_tokens"] = anthropic_body["max_tokens"]
    if "temperature" in anthropic_body:
        payload["temperature"] = anthropic_body["temperature"]
    if "stop_sequences" in anthropic_body:
        payload["stop"] = anthropic_body["stop_sequences"]
    if "tool_choice" in anthropic_body:
        tc = anthropic_body["tool_choice"]
        if isinstance(tc, dict):
            if tc.get("type") == "auto":
                payload["tool_choice"] = "auto"
            elif tc.get("type") == "any":
                payload["tool_choice"] = "required"
            elif tc.get("type") == "tool":
                payload["tool_choice"] = {"type": "function", "function": {"name": tc.get("name")}}
        elif isinstance(tc, str):
            payload["tool_choice"] = tc

    effort = _map_thinking_to_reasoning_effort(anthropic_body.get("thinking"))
    if effort and provider_id in ("gemini", "grok", "openai"):
        payload["reasoning_effort"] = effort

    return payload


class OpenAIToAnthropicSSETranslator:
    """Stateful OpenAI Chat SSE -> Anthropic Messages SSE translator.

    Fixes:
    - Translates delta.reasoning_content and delta.reasoning -> Anthropic thinking_delta + signature_delta.
    - Closes thinking block cleanly when either content OR tool_calls starts.
    - Emits real prompt_tokens / cached_tokens / completion_tokens when upstream sends usage.
    - Converts in-stream chunk.error into Anthropic event: error.
    - Buffers/repairs malformed tool call JSON when repair_tools=True.
    """

    def __init__(self, msg_id: str, model: str, est_input_tokens: int = 1):
        self.msg_id = msg_id
        self.model = model
        self.est_input_tokens = max(1, est_input_tokens)

        self.next_block_idx = 0
        self.thinking_block_idx: Optional[int] = None
        self.thinking_block_open = False
        self.text_block_idx: Optional[int] = None
        self.text_block_open = False

        self.active_tools: Dict[int, Dict[str, Any]] = {}
        self.open_tool_blocks: List[int] = []
        self.accumulated_output = ""
        self.final_stop_reason = "end_turn"
        self.usage_input_tokens: Optional[int] = None
        self.usage_cached_tokens: int = 0
        self.usage_output_tokens: Optional[int] = None

    def start_events(self) -> List[Tuple[str, Dict[str, Any]]]:
        return [(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": self.msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": self.model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": self.est_input_tokens, "output_tokens": 0},
                },
            },
        )]

    def _close_thinking(self, events: List[Tuple[str, Dict[str, Any]]]) -> None:
        if self.thinking_block_open and self.thinking_block_idx is not None:
            events.append((
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": self.thinking_block_idx,
                    "delta": {"type": "signature_delta", "signature": str(int(time.time() * 1000))},
                },
            ))
            events.append((
                "content_block_stop",
                {"type": "content_block_stop", "index": self.thinking_block_idx},
            ))
            self.thinking_block_open = False

    def _close_text(self, events: List[Tuple[str, Dict[str, Any]]]) -> None:
        if self.text_block_open and self.text_block_idx is not None:
            events.append((
                "content_block_stop",
                {"type": "content_block_stop", "index": self.text_block_idx},
            ))
            self.text_block_open = False

    def _record_usage(self, usage: Dict[str, Any]) -> None:
        if not isinstance(usage, dict):
            return
        pt = usage.get("prompt_tokens")
        ct = usage.get("completion_tokens")
        details = usage.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens") or usage.get("cache_read_input_tokens") or 0
        if isinstance(pt, int) and pt >= 0:
            self.usage_cached_tokens = int(cached) if isinstance(cached, int) and cached >= 0 else 0
            self.usage_input_tokens = max(0, pt - self.usage_cached_tokens)
        if isinstance(ct, int) and ct >= 0:
            self.usage_output_tokens = ct

    def feed_chunk(self, chunk: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
        events: List[Tuple[str, Dict[str, Any]]] = []
        if not isinstance(chunk, dict):
            return events

        if chunk.get("error"):
            err = chunk["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            events.append(("error", {"type": "error", "error": {"type": "api_error", "message": msg}}))
            return events

        if chunk.get("usage"):
            self._record_usage(chunk["usage"])

        choices = chunk.get("choices") or []
        if not choices:
            return events
        choice = choices[0] or {}
        delta = choice.get("delta") or {}

        # 1. Reasoning / thinking stream (DeepSeek, Qwen, GLM, OpenRouter, Gemini)
        reasoning = delta.get("reasoning_content")
        if reasoning is None:
            reasoning = delta.get("reasoning")
        if reasoning:
            self.accumulated_output += str(reasoning)
            if not self.thinking_block_open:
                self.thinking_block_idx = self.next_block_idx
                self.next_block_idx += 1
                events.append((
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": self.thinking_block_idx,
                        "content_block": {"type": "thinking", "thinking": ""},
                    },
                ))
                self.thinking_block_open = True
            events.append((
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": self.thinking_block_idx,
                    "delta": {"type": "thinking_delta", "thinking": str(reasoning)},
                },
            ))

        # 2. Normal assistant text
        content = delta.get("content")
        if content:
            self._close_thinking(events)
            self.accumulated_output += content
            if not self.text_block_open:
                self.text_block_idx = self.next_block_idx
                self.next_block_idx += 1
                events.append((
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": self.text_block_idx,
                        "content_block": {"type": "text", "text": ""},
                    },
                ))
                self.text_block_open = True
            events.append((
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": self.text_block_idx,
                    "delta": {"type": "text_delta", "text": content},
                },
            ))

        # 3. Tool calls
        tool_calls = delta.get("tool_calls")
        if tool_calls:
            self._close_thinking(events)
            self._close_text(events)
            for tc in tool_calls:
                tc_idx = tc.get("index", 0)
                if tc_idx not in self.active_tools:
                    b_idx = self.next_block_idx
                    self.next_block_idx += 1
                    call_id = tc.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"
                    fn_name = (tc.get("function") or {}).get("name") or "tool"
                    self.active_tools[tc_idx] = {
                        "block_idx": b_idx,
                        "id": call_id,
                        "name": fn_name,
                    }
                    self.open_tool_blocks.append(b_idx)
                    events.append((
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": b_idx,
                            "content_block": {"type": "tool_use", "id": call_id, "name": fn_name, "input": {}},
                        },
                    ))
                else:
                    if tc.get("id"):
                        self.active_tools[tc_idx]["id"] = tc["id"]
                    if (tc.get("function") or {}).get("name"):
                        self.active_tools[tc_idx]["name"] = tc["function"]["name"]

                fn_args = (tc.get("function") or {}).get("arguments")
                if fn_args:
                    self.accumulated_output += fn_args
                    b_idx = self.active_tools[tc_idx]["block_idx"]
                    events.append((
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": b_idx,
                            "delta": {"type": "input_json_delta", "partial_json": fn_args},
                        },
                    ))

        finish_reason = choice.get("finish_reason")
        if finish_reason:
            if finish_reason == "length":
                self.final_stop_reason = "max_tokens"
            elif finish_reason in ("tool_calls", "function_call"):
                self.final_stop_reason = "tool_use"
            else:
                self.final_stop_reason = "tool_use" if self.active_tools else "end_turn"

        return events

    def finish_events(self) -> List[Tuple[str, Dict[str, Any]]]:
        events: List[Tuple[str, Dict[str, Any]]] = []
        self._close_thinking(events)
        self._close_text(events)
        for b_idx in sorted(self.open_tool_blocks):
            events.append(("content_block_stop", {"type": "content_block_stop", "index": b_idx}))
        if not self.accumulated_output and not self.active_tools:
            events.append((
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            ))
            events.append((
                "content_block_delta",
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " "}},
            ))
            events.append(("content_block_stop", {"type": "content_block_stop", "index": 0}))

        out_tokens = (
            self.usage_output_tokens
            if self.usage_output_tokens is not None
            else max(1, estimate_tokens(self.accumulated_output))
        )
        usage_payload: Dict[str, Any] = {"output_tokens": max(1, out_tokens)}
        if self.usage_input_tokens is not None:
            usage_payload["input_tokens"] = self.usage_input_tokens
        if self.usage_cached_tokens > 0:
            usage_payload["cache_read_input_tokens"] = self.usage_cached_tokens

        events.append((
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": self.final_stop_reason, "stop_sequence": None},
                "usage": usage_payload,
            },
        ))
        events.append(("message_stop", {"type": "message_stop"}))
        return events


def openai_response_to_anthropic(resp_data: Dict[str, Any], msg_id: str, target_model: str) -> Dict[str, Any]:
    """Convert non-streaming OpenAI Chat JSON response to Anthropic Messages JSON with tool repair."""
    choices = resp_data.get("choices") or [{}]
    msg = (choices[0] or {}).get("message") or {}
    content_text = msg.get("content") or ""
    reasoning_text = msg.get("reasoning_content") or msg.get("reasoning") or ""
    tool_calls = msg.get("tool_calls") or []

    content_blocks: List[Dict[str, Any]] = []
    if reasoning_text:
        content_blocks.append({
            "type": "thinking",
            "thinking": str(reasoning_text),
            "signature": str(int(time.time() * 1000)),
        })
    if content_text:
        content_blocks.append({"type": "text", "text": content_text})

    stop_reason = "end_turn"
    if tool_calls:
        stop_reason = "tool_use"
        for tc in tool_calls:
            fn = tc.get("function") or {}
            args_parsed, _ = repair_tool_json(fn.get("arguments", "{}"))
            content_blocks.append({
                "type": "tool_use",
                "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:20]}",
                "name": fn.get("name"),
                "input": args_parsed,
            })

    if not content_blocks:
        content_blocks.append({"type": "text", "text": " "})

    usage = resp_data.get("usage") or {}
    pt = usage.get("prompt_tokens")
    ct = usage.get("completion_tokens")
    cached = ((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0
    usage_out: Dict[str, Any] = {
        "input_tokens": max(1, pt - cached) if isinstance(pt, int) else 1,
        "output_tokens": max(1, ct) if isinstance(ct, int) else max(1, estimate_tokens(content_text)),
    }
    if isinstance(cached, int) and cached > 0:
        usage_out["cache_read_input_tokens"] = cached

    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": target_model,
        "content": content_blocks,
        "stop_reason": stop_reason,
        "usage": usage_out,
    }

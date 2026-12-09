"""Protocol-agnostic ingress routing & OpenAI Chat / Responses <-> Anthropic translation.

Enables `clhub bridge` to act as a universal local model kernel serving:
- Anthropic Messages API:  POST [/providers/<id>]/v1/messages
- OpenAI Chat Completions: POST [/providers/<id>]/v1/chat/completions
- OpenAI Responses API:    POST [/providers/<id>]/v1/responses

Zero external dependencies (Python 3.8+ standard library only).
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import uuid
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

_MODEL_CONTEXT_SUFFIX_RE = re.compile(r"\[\w+\]$")


def normalize_model_name(model: Optional[str]) -> str:
    """Strip Claude Code context suffixes like `[1m]` or `[200k]` from model IDs."""
    if not model or not isinstance(model, str):
        return ""
    return _MODEL_CONTEXT_SUFFIX_RE.sub("", model.strip())


def _split_route_segments(path: str) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
    """Extract optional /providers/<pid>, /tasks/<tid>, /wt/<wt> prefixes from path."""
    clean = (path or "").split("?", 1)[0].rstrip("/")
    parts = [p for p in clean.split("/") if p]
    provider_id: Optional[str] = None
    task_id: Optional[str] = None
    worktree: Optional[str] = None

    idx = 0
    while idx + 1 < len(parts):
        seg = parts[idx]
        val = urllib.parse.unquote(parts[idx + 1]).strip()
        if seg == "providers" and provider_id is None and val:
            provider_id = val
            idx += 2
        elif seg == "tasks" and task_id is None and val:
            task_id = val
            idx += 2
        elif seg in ("wt", "worktrees") and worktree is None and val:
            worktree = val
            idx += 2
        else:
            break

    rest = "/" + "/".join(parts[idx:]) if idx < len(parts) else ""
    return provider_id, task_id, worktree, rest


def extract_request_context(path: str, headers: Optional[Mapping[str, Any]] = None) -> Tuple[str, str]:
    """Extract (task_id, worktree) from HTTP headers, URL path prefixes, or query params.

    Precedence: HTTP header > URL path prefix > URL query param > default.
    """
    _, path_task, path_wt, _ = _split_route_segments(path)

    query_task: Optional[str] = None
    query_wt: Optional[str] = None
    if "?" in (path or ""):
        qs = urllib.parse.parse_qs(path.split("?", 1)[1], keep_blank_values=False)
        if qs.get("task_id"):
            query_task = qs["task_id"][0].strip()
        if qs.get("worktree"):
            query_wt = qs["worktree"][0].strip()

    hdr_task = ""
    hdr_wt = ""
    if headers is not None:
        hdr_task = str(
            headers.get("x-clhub-task-id")
            or headers.get("X-Clhub-Task-Id")
            or ""
        ).strip()
        hdr_wt = str(
            headers.get("x-clhub-worktree")
            or headers.get("X-Clhub-Worktree")
            or ""
        ).strip()

    task_id = (hdr_task or path_task or query_task or "unscoped")[:128]
    worktree = (hdr_wt or path_wt or query_wt or "")[:128]
    return task_id, worktree


def parse_ingress_route(path: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse HTTP request path into (provider_id_or_None, endpoint_kind).

    endpoint_kind is one of:
      'anthropic_messages', 'openai_chat', 'openai_responses', 'count_tokens', None
    """
    provider_id, _, _, rest = _split_route_segments(path)

    if rest.endswith("/count_tokens"):
        return provider_id, "count_tokens"
    if rest in ("/v1/messages", "/messages") or rest.endswith("/v1/messages"):
        return provider_id, "anthropic_messages"
    if rest in ("/v1/chat/completions", "/chat/completions") or rest.endswith("/chat/completions"):
        return provider_id, "openai_chat"
    if rest in ("/v1/responses", "/responses") or rest.endswith("/v1/responses"):
        return provider_id, "openai_responses"
    return provider_id, None


def _stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype in ("text", "input_text", "output_text") and isinstance(item.get("text"), str):
                    parts.append(item["text"])
        return "\n".join(parts)
    return str(content)


def _convert_openai_content_to_anthropic_blocks(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return _stringify_content(content)

    blocks: List[Dict[str, Any]] = []
    for item in content:
        if isinstance(item, str):
            blocks.append({"type": "text", "text": item})
            continue
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype in ("text", "input_text", "output_text"):
            blocks.append({"type": "text", "text": str(item.get("text") or "")})
        elif itype in ("image_url", "input_image"):
            url_val = item.get("image_url")
            if isinstance(url_val, dict):
                url_val = url_val.get("url", "")
            url_str = str(url_val or "")
            if url_str.startswith("data:") and ";base64," in url_str:
                header, b64 = url_str.split(";base64,", 1)
                media_type = header[5:] or "image/png"
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                })
            elif url_str:
                blocks.append({"type": "image", "source": {"type": "url", "url": url_str}})
    if not blocks:
        return ""
    if len(blocks) == 1 and blocks[0].get("type") == "text":
        return blocks[0]["text"]
    return blocks


def _append_merged_message(out: List[Dict[str, Any]], role: str, blocks: List[Dict[str, Any]]) -> None:
    if not blocks:
        return
    if out and out[-1]["role"] == role:
        prev = out[-1]["content"]
        if isinstance(prev, str):
            prev_blocks: List[Dict[str, Any]] = [{"type": "text", "text": prev}] if prev else []
        else:
            prev_blocks = list(prev)
        out[-1]["content"] = prev_blocks + blocks
    else:
        if len(blocks) == 1 and blocks[0].get("type") == "text":
            out.append({"role": role, "content": blocks[0]["text"]})
        else:
            out.append({"role": role, "content": blocks})


def openai_chat_to_anthropic(req_data: Dict[str, Any]) -> Dict[str, Any]:
    """Translate an OpenAI `/v1/chat/completions` payload into Anthropic `/v1/messages` format."""
    system_parts: List[str] = []
    anth_messages: List[Dict[str, Any]] = []

    for msg in req_data.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        if role in ("system", "developer"):
            txt = _stringify_content(msg.get("content"))
            if txt:
                system_parts.append(txt)
            continue

        if role == "tool":
            tool_call_id = str(msg.get("tool_call_id") or f"toolu_{uuid.uuid4().hex[:16]}")
            result_block = {
                "type": "tool_result",
                "tool_use_id": tool_call_id,
                "content": _stringify_content(msg.get("content")),
            }
            _append_merged_message(anth_messages, "user", [result_block])
            continue

        if role == "assistant":
            blocks: List[Dict[str, Any]] = []
            txt = _stringify_content(msg.get("content"))
            if txt:
                blocks.append({"type": "text", "text": txt})
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                raw_args = fn.get("arguments", "{}")
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                    except Exception:
                        parsed_args = {"raw": raw_args}
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                else:
                    parsed_args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
                    "name": str(fn.get("name") or tc.get("name") or "tool"),
                    "input": parsed_args if isinstance(parsed_args, dict) else {"value": parsed_args},
                })
            if blocks:
                _append_merged_message(anth_messages, "assistant", blocks)
            continue

        # Default user turn
        converted = _convert_openai_content_to_anthropic_blocks(msg.get("content"))
        if isinstance(converted, str):
            _append_merged_message(anth_messages, "user", [{"type": "text", "text": converted}])
        elif isinstance(converted, list):
            _append_merged_message(anth_messages, "user", converted)

    if not anth_messages:
        anth_messages = [{"role": "user", "content": ""}]

    out: Dict[str, Any] = {
        "model": normalize_model_name(req_data.get("model")),
        "messages": anth_messages,
        "max_tokens": int(req_data.get("max_completion_tokens") or req_data.get("max_tokens") or 4096),
        "stream": bool(req_data.get("stream", False)),
    }
    if system_parts:
        out["system"] = "\n\n".join(system_parts)
    if req_data.get("temperature") is not None:
        out["temperature"] = req_data["temperature"]
    if req_data.get("top_p") is not None:
        out["top_p"] = req_data["top_p"]
    if req_data.get("stop"):
        stop_val = req_data["stop"]
        out["stop_sequences"] = [stop_val] if isinstance(stop_val, str) else list(stop_val)

    anth_tools: List[Dict[str, Any]] = []
    for t in req_data.get("tools") or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            anth_tools.append({
                "name": str(fn.get("name") or ""),
                "description": str(fn.get("description") or ""),
                "input_schema": fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object", "properties": {}},
            })
        elif t.get("name"):
            anth_tools.append({
                "name": str(t.get("name") or ""),
                "description": str(t.get("description") or ""),
                "input_schema": t.get("parameters") or t.get("input_schema") or {"type": "object", "properties": {}},
            })
    if anth_tools:
        out["tools"] = anth_tools

    return out


def openai_responses_to_anthropic(req_data: Dict[str, Any]) -> Dict[str, Any]:
    """Translate an OpenAI `/v1/responses` payload into Anthropic `/v1/messages` format."""
    system_parts: List[str] = []
    instructions = req_data.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_parts.append(instructions.strip())

    anth_messages: List[Dict[str, Any]] = []
    raw_input = req_data.get("input")

    if isinstance(raw_input, str):
        anth_messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str):
                _append_merged_message(anth_messages, "user", [{"type": "text", "text": item}])
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "function_call":
                raw_args = item.get("arguments", "{}")
                try:
                    parsed = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else (raw_args if isinstance(raw_args, dict) else {})
                except Exception:
                    parsed = {"raw": str(raw_args)}
                _append_merged_message(anth_messages, "assistant", [{
                    "type": "tool_use",
                    "id": str(item.get("call_id") or item.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
                    "name": str(item.get("name") or "tool"),
                    "input": parsed if isinstance(parsed, dict) else {"value": parsed},
                }])
                continue
            if itype == "function_call_output":
                _append_merged_message(anth_messages, "user", [{
                    "type": "tool_result",
                    "tool_use_id": str(item.get("call_id") or f"toolu_{uuid.uuid4().hex[:16]}"),
                    "content": _stringify_content(item.get("output")),
                }])
                continue

            role = str(item.get("role") or "user")
            if role in ("system", "developer"):
                txt = _stringify_content(item.get("content"))
                if txt:
                    system_parts.append(txt)
                continue
            converted = _convert_openai_content_to_anthropic_blocks(item.get("content"))
            blocks = [{"type": "text", "text": converted}] if isinstance(converted, str) else list(converted)
            _append_merged_message(anth_messages, "assistant" if role == "assistant" else "user", blocks)

    if not anth_messages:
        anth_messages = [{"role": "user", "content": ""}]

    out: Dict[str, Any] = {
        "model": normalize_model_name(req_data.get("model")),
        "messages": anth_messages,
        "max_tokens": int(req_data.get("max_output_tokens") or req_data.get("max_tokens") or 4096),
        "stream": bool(req_data.get("stream", False)),
    }
    if system_parts:
        out["system"] = "\n\n".join(system_parts)
    if req_data.get("temperature") is not None:
        out["temperature"] = req_data["temperature"]
    if req_data.get("top_p") is not None:
        out["top_p"] = req_data["top_p"]

    anth_tools: List[Dict[str, Any]] = []
    for t in req_data.get("tools") or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function":
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            anth_tools.append({
                "name": str(fn.get("name") or ""),
                "description": str(fn.get("description") or ""),
                "input_schema": fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object", "properties": {}},
            })
    if anth_tools:
        out["tools"] = anth_tools

    return out


def _map_anthropic_stop_to_openai(stop_reason: Optional[str]) -> str:
    mapping = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
    }
    return mapping.get(stop_reason or "", "stop")


def anthropic_to_openai_chat_response(anth_resp: Dict[str, Any], model: Optional[str] = None) -> Dict[str, Any]:
    """Convert a non-streaming Anthropic Messages response into OpenAI Chat Completions JSON."""
    text_parts: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    for block in anth_resp.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text_parts.append(str(block.get("text") or ""))
        elif btype == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                },
            })

    msg: Dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text_parts) if text_parts else (None if tool_calls else ""),
    }
    if tool_calls:
        msg["tool_calls"] = tool_calls

    usage = anth_resp.get("usage") or {}
    in_tok = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or anth_resp.get("model") or "clhub",
        "choices": [{
            "index": 0,
            "message": msg,
            "finish_reason": _map_anthropic_stop_to_openai(anth_resp.get("stop_reason")),
        }],
        "usage": {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
        },
    }


def anthropic_to_openai_responses_response(anth_resp: Dict[str, Any], model: Optional[str] = None) -> Dict[str, Any]:
    """Convert a non-streaming Anthropic Messages response into OpenAI Responses API JSON."""
    resp_id = f"resp_{uuid.uuid4().hex[:24]}"
    text_parts: List[str] = []
    output_items: List[Dict[str, Any]] = []

    for block in anth_resp.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = str(block.get("text") or "")
            text_parts.append(txt)
        elif btype == "tool_use":
            call_id = str(block.get("id") or f"call_{uuid.uuid4().hex[:16]}")
            output_items.append({
                "id": f"fc_{uuid.uuid4().hex[:16]}",
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": str(block.get("name") or ""),
                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
            })

    full_text = "".join(text_parts)
    if full_text or not output_items:
        output_items.insert(0, {
            "id": f"msg_{uuid.uuid4().hex[:16]}",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": full_text, "annotations": []}],
        })

    usage = anth_resp.get("usage") or {}
    in_tok = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)

    return {
        "id": resp_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model or anth_resp.get("model") or "clhub",
        "output": output_items,
        "output_text": full_text,
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
        },
    }


class AnthropicToOpenAIChatSSETranslator:
    """Translates Anthropic SSE events into OpenAI `/v1/chat/completions` SSE chunks."""

    def __init__(self, model: str) -> None:
        self.chat_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self.model = model or "clhub"
        self._sent_role = False
        self._tool_idx_by_block: Dict[int, int] = {}
        self._next_tool_idx = 0
        self._finish_reason = "stop"
        self._done_sent = False

    def _chunk(self, delta: Dict[str, Any], finish_reason: Optional[str] = None) -> bytes:
        payload = {
            "id": self.chat_id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    def feed_event(self, event_name: str, data: Dict[str, Any]) -> List[bytes]:
        out: List[bytes] = []
        etype = data.get("type") or event_name

        if etype == "message_start" and not self._sent_role:
            self._sent_role = True
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            if isinstance(msg.get("model"), str) and msg["model"]:
                self.model = msg["model"]
            out.append(self._chunk({"role": "assistant", "content": ""}))
            return out

        if etype == "content_block_start":
            idx = int(data.get("index") or 0)
            cb = data.get("content_block") if isinstance(data.get("content_block"), dict) else {}
            if cb.get("type") == "tool_use":
                if not self._sent_role:
                    self._sent_role = True
                    out.append(self._chunk({"role": "assistant", "content": None}))
                t_idx = self._next_tool_idx
                self._next_tool_idx += 1
                self._tool_idx_by_block[idx] = t_idx
                out.append(self._chunk({
                    "tool_calls": [{
                        "index": t_idx,
                        "id": str(cb.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
                        "type": "function",
                        "function": {"name": str(cb.get("name") or ""), "arguments": ""},
                    }]
                }))
            return out

        if etype == "content_block_delta":
            idx = int(data.get("index") or 0)
            delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                txt = str(delta.get("text") or "")
                if txt:
                    if not self._sent_role:
                        self._sent_role = True
                        out.append(self._chunk({"role": "assistant", "content": ""}))
                    out.append(self._chunk({"content": txt}))
            elif dtype == "input_json_delta":
                pj = str(delta.get("partial_json") or "")
                if pj and idx in self._tool_idx_by_block:
                    out.append(self._chunk({
                        "tool_calls": [{
                            "index": self._tool_idx_by_block[idx],
                            "function": {"arguments": pj},
                        }]
                    }))
            return out

        if etype == "message_delta":
            delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                self._finish_reason = _map_anthropic_stop_to_openai(delta.get("stop_reason"))
            return out

        if etype == "message_stop" and not self._done_sent:
            self._done_sent = True
            out.append(self._chunk({}, finish_reason=self._finish_reason))
            out.append(b"data: [DONE]\n\n")
            return out

        return out

    def finish(self) -> List[bytes]:
        if self._done_sent:
            return []
        self._done_sent = True
        return [self._chunk({}, finish_reason=self._finish_reason), b"data: [DONE]\n\n"]


class AnthropicToOpenAIResponsesSSETranslator:
    """Translates Anthropic SSE events into OpenAI `/v1/responses` SSE events."""

    def __init__(self, model: str) -> None:
        self.resp_id = f"resp_{uuid.uuid4().hex[:24]}"
        self.msg_item_id = f"msg_{uuid.uuid4().hex[:16]}"
        self.created = int(time.time())
        self.model = model or "clhub"
        self._started = False
        self._completed = False
        self._text_parts: List[str] = []
        self._tool_blocks: Dict[int, Dict[str, Any]] = {}
        self._in_tokens = 0
        self._out_tokens = 0

    @staticmethod
    def _sse(event_name: str, payload: Dict[str, Any]) -> bytes:
        return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    def _ensure_started(self) -> List[bytes]:
        if self._started:
            return []
        self._started = True
        return [self._sse("response.created", {
            "type": "response.created",
            "response": {
                "id": self.resp_id,
                "object": "response",
                "created_at": self.created,
                "status": "in_progress",
                "model": self.model,
                "output": [],
            },
        })]

    def feed_event(self, event_name: str, data: Dict[str, Any]) -> List[bytes]:
        out: List[bytes] = []
        etype = data.get("type") or event_name

        if etype == "message_start":
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            if isinstance(msg.get("model"), str) and msg["model"]:
                self.model = msg["model"]
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            self._in_tokens = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
            out.extend(self._ensure_started())
            return out

        if etype == "content_block_start":
            out.extend(self._ensure_started())
            idx = int(data.get("index") or 0)
            cb = data.get("content_block") if isinstance(data.get("content_block"), dict) else {}
            if cb.get("type") == "tool_use":
                item_id = f"fc_{uuid.uuid4().hex[:16]}"
                call_id = str(cb.get("id") or f"call_{uuid.uuid4().hex[:16]}")
                name = str(cb.get("name") or "")
                self._tool_blocks[idx] = {"id": item_id, "call_id": call_id, "name": name, "args": []}
                out.append(self._sse("response.output_item.added", {
                    "type": "response.output_item.added",
                    "output_index": idx,
                    "item": {
                        "id": item_id,
                        "type": "function_call",
                        "status": "in_progress",
                        "call_id": call_id,
                        "name": name,
                        "arguments": "",
                    },
                }))
            return out

        if etype == "content_block_delta":
            out.extend(self._ensure_started())
            idx = int(data.get("index") or 0)
            delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                txt = str(delta.get("text") or "")
                if txt:
                    self._text_parts.append(txt)
                    out.append(self._sse("response.output_text.delta", {
                        "type": "response.output_text.delta",
                        "item_id": self.msg_item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "delta": txt,
                    }))
            elif dtype == "input_json_delta" and idx in self._tool_blocks:
                pj = str(delta.get("partial_json") or "")
                if pj:
                    self._tool_blocks[idx]["args"].append(pj)
                    out.append(self._sse("response.function_call_arguments.delta", {
                        "type": "response.function_call_arguments.delta",
                        "item_id": self._tool_blocks[idx]["id"],
                        "output_index": idx,
                        "delta": pj,
                    }))
            return out

        if etype == "message_delta":
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            if usage.get("output_tokens") is not None:
                self._out_tokens = int(usage["output_tokens"])
            return out

        if etype == "message_stop":
            out.extend(self.finish())
            return out

        return out

    def finish(self) -> List[bytes]:
        if self._completed:
            return []
        self._completed = True
        out = self._ensure_started()
        full_text = "".join(self._text_parts)
        output_items: List[Dict[str, Any]] = []
        if full_text or not self._tool_blocks:
            out.append(self._sse("response.output_text.done", {
                "type": "response.output_text.done",
                "item_id": self.msg_item_id,
                "output_index": 0,
                "content_index": 0,
                "text": full_text,
            }))
            output_items.append({
                "id": self.msg_item_id,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": full_text, "annotations": []}],
            })
        for idx in sorted(self._tool_blocks):
            tb = self._tool_blocks[idx]
            args_str = "".join(tb["args"]) or "{}"
            item = {
                "id": tb["id"],
                "type": "function_call",
                "status": "completed",
                "call_id": tb["call_id"],
                "name": tb["name"],
                "arguments": args_str,
            }
            output_items.append(item)
            out.append(self._sse("response.output_item.done", {
                "type": "response.output_item.done",
                "output_index": idx,
                "item": item,
            }))

        out.append(self._sse("response.completed", {
            "type": "response.completed",
            "response": {
                "id": self.resp_id,
                "object": "response",
                "created_at": self.created,
                "status": "completed",
                "model": self.model,
                "output": output_items,
                "output_text": full_text,
                "usage": {
                    "input_tokens": self._in_tokens,
                    "output_tokens": self._out_tokens,
                    "total_tokens": self._in_tokens + self._out_tokens,
                },
            },
        }))
        return out

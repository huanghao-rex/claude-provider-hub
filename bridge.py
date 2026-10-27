#!/usr/bin/env python3
"""
clagy bridge - Universal Multi-Provider Bridge for Anthropic Claude Code CLI.
Bridges Claude Code to Google Antigravity (AGY), OpenAI Codex, DeepSeek, xAI Grok,
Zhipu z.ai, Alibaba Qwen, Moonshot Kimi, Xiaomi MiMo, MiniMax, and Local Ollama.
"""

import sys
import os
import json
import re
import uuid
import time
import argparse
import subprocess
import socket
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

DEFAULT_PORT = 58488
DEFAULT_MODEL = "gemini-3.8-flash-high"
AGY_BIN = os.path.expanduser("~/.local/bin/agy")
PROVIDERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "providers.json")

# Map standard Claude models to AGY models
AGY_MODEL_MAP = {
    "claude-3-5-sonnet-20241022": "gemini-3.8-flash-high",
    "claude-3-5-sonnet": "gemini-3.8-flash-high",
    "claude-3-7-sonnet": "gemini-3.8-flash-high",
    "claude-sonnet-4-6": "gemini-3.8-flash-high",
    "claude-opus-4-6-thinking": "gemini-4-argon-high",
    "claude-3-opus-20240229": "gemini-4-argon-high",
    "claude-3-haiku-20240307": "gemini-3.8-flash-high",
    "gemini-3.8-flash": "gemini-3.8-flash-high",
    "gemini-4-argon": "gemini-4-argon-high",
}

def load_providers():
    if os.path.exists(PROVIDERS_FILE):
        try:
            with open(PROVIDERS_FILE, "r", encoding="utf-8") as f:
                return json.load(f).get("providers", [])
        except Exception:
            pass
    return []

def get_provider(provider_id):
    for p in load_providers():
        if p.get("id") == provider_id or p.get("alias") == provider_id:
            return p
    return None

def get_provider_key(provider, auth_header=None):
    # If client passed an actual token in Authorization header
    if auth_header and not auth_header.startswith("Bearer clagy-"):
        token = auth_header.replace("Bearer ", "").strip()
        if token:
            return token
    # Check env vars
    key_env = provider.get("key_env")
    if key_env and os.environ.get(key_env):
        return os.environ.get(key_env)
    alt_env = provider.get("alt_env")
    if alt_env and os.environ.get(alt_env):
        return os.environ.get(alt_env)
    # Check stored key file ~/.config/clagy/keys/<provider_id>
    key_file = os.path.expanduser(f"~/.config/clagy/keys/{provider.get('id')}")
    if os.path.exists(key_file):
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                k = f.read().strip()
                if k:
                    return k
        except Exception:
            pass
    return None

def resolve_agy_model(requested_model):
    if requested_model in AGY_MODEL_MAP:
        return AGY_MODEL_MAP[requested_model]
    if requested_model.startswith("gemini-") or requested_model.startswith("claude-"):
        return requested_model
    return DEFAULT_MODEL

def format_anthropic_to_prompt(system_prompt, messages, tools):
    parts = []
    
    if system_prompt:
        if isinstance(system_prompt, list):
            sys_text = "\n".join(b.get("text", "") for b in system_prompt if isinstance(b, dict))
        else:
            sys_text = str(system_prompt)
        parts.append(f"=== System Instructions ===\n{sys_text}\n")
    
    if tools:
        parts.append("=== Available Tools ===")
        parts.append("You have access to the following tools to execute tasks. When you need to call a tool, you MUST output ONLY the tool call block in the following format and nothing else:\n")
        parts.append("<tool_call>\n{\"name\": \"<tool_name>\", \"arguments\": {<tool_args>}}\n</tool_call>\n")
        parts.append("Tool Definitions:")
        for t in tools:
            name = t.get("name")
            desc = t.get("description", "")
            schema = json.dumps(t.get("input_schema", {}))
            parts.append(f"- Tool `{name}`: {desc}\n  Schema: {schema}")
        parts.append("\nIf no tool is required, respond with normal conversational text.\n")
        
    parts.append("=== Conversation History ===")
    for msg in messages:
        role = msg.get("role", "user").capitalize()
        content = msg.get("content", "")
        if isinstance(content, str):
            parts.append(f"[{role}]:\n{content}\n")
        elif isinstance(content, list):
            block_texts = []
            for block in content:
                if isinstance(block, dict):
                    btype = block.get("type")
                    if btype == "text":
                        block_texts.append(block.get("text", ""))
                    elif btype == "tool_use":
                        t_name = block.get("name")
                        t_input = json.dumps(block.get("input", {}))
                        block_texts.append(f"<tool_call>\n{{\"name\": \"{t_name}\", \"arguments\": {t_input}}}\n</tool_call>")
                    elif btype == "tool_result":
                        t_id = block.get("tool_use_id", "")
                        t_out = block.get("content", "")
                        if isinstance(t_out, list):
                            t_out = "\n".join(b.get("text", "") for b in t_out if isinstance(b, dict))
                        block_texts.append(f"[Tool Result for {t_id}]:\n{t_out}")
            parts.append(f"[{role}]:\n" + "\n".join(block_texts) + "\n")
            
    parts.append("[Assistant]:\n")
    return "\n".join(parts)

def parse_tool_calls(text):
    """Extract tool calls from <tool_call> tags."""
    tool_calls = []
    pattern = r'<tool_call>\s*(\{.*?\})\s*</tool_call>'
    matches = list(re.finditer(pattern, text, re.DOTALL))
    if not matches:
        return None, text
    
    clean_text = re.sub(pattern, '', text, flags=re.DOTALL).strip()
    for m in matches:
        raw_json = m.group(1)
        try:
            data = json.loads(raw_json)
            name = data.get("name")
            args = data.get("arguments", {})
            if name:
                tool_calls.append({"name": name, "arguments": args})
        except Exception:
            pass
            
    return tool_calls if tool_calls else None, clean_text

def anthropic_to_openai_chat(anthropic_body, default_model):
    messages = []
    sys_prompt = anthropic_body.get("system")
    if sys_prompt:
        if isinstance(sys_prompt, list):
            sys_text = "\n".join(b.get("text", "") for b in sys_prompt if isinstance(b, dict))
        else:
            sys_text = str(sys_prompt)
        messages.append({"role": "system", "content": sys_text})
        
    for msg in anthropic_body.get("messages", []):
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
        elif isinstance(content, list):
            text_blocks = []
            for b in content:
                if isinstance(b, dict):
                    if b.get("type") == "text":
                        text_blocks.append(b.get("text", ""))
                    elif b.get("type") == "tool_result":
                        content_val = b.get("content", "")
                        if isinstance(content_val, list):
                            content_val = "\n".join(item.get("text", "") for item in content_val if isinstance(item, dict))
                        text_blocks.append(f"[Tool Result for {b.get('tool_use_id', '')}]: {content_val}")
            messages.append({"role": role, "content": "\n".join(text_blocks)})
            
    tools = []
    for t in anthropic_body.get("tools", []):
        tools.append({
            "type": "function",
            "function": {
                "name": t.get("name"),
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {})
            }
        })
        
    payload = {
        "model": default_model,
        "messages": messages,
        "stream": anthropic_body.get("stream", True)
    }
    if tools:
        payload["tools"] = tools
        
    return payload

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

class ClagyHandler(BaseHTTPRequestHandler):
    def send_chunk(self, data: bytes):
        length = hex(len(data))[2:].encode('ascii')
        self.wfile.write(length + b'\r\n' + data + b'\r\n')
        self.wfile.flush()

    def end_chunks(self):
        self.wfile.write(b'0\r\n\r\n')
        self.wfile.flush()

    def send_sse_event(self, event: str, data: dict):
        line = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode('utf-8')
        self.send_chunk(line)

    def extract_provider_id(self):
        clean_path = self.path.split('?')[0]
        if clean_path.startswith('/providers/'):
            parts = clean_path.split('/')
            if len(parts) >= 3:
                return parts[2]
        header_p = self.headers.get("x-target-provider") or self.headers.get("x-clagy-provider")
        if header_p:
            return header_p
        return "agy"

    def do_GET(self):
        clean_path = self.path.split('?')[0]
        if clean_path in ('/health', '/v1/health') or clean_path.endswith('/health'):
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            providers = [p.get("id") for p in load_providers()]
            self.wfile.write(json.dumps({
                "status": "clagy",
                "version": "2.0",
                "supported_providers": providers
            }).encode())
            return
            
        if clean_path.endswith('/models'):
            provider_id = self.extract_provider_id()
            provider = get_provider(provider_id)
            models = provider.get("models", ["default-model"]) if provider else ["gemini-3.8-flash-high", "gemini-4-argon-high", "claude-sonnet-4-6"]
            
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            models_data = {
                "object": "list",
                "data": [{"id": m, "object": "model", "created": int(time.time()), "owned_by": provider_id} for m in models]
            }
            self.wfile.write(json.dumps(models_data).encode())
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        clean_path = self.path.split('?')[0]
        
        # Token count endpoint
        if clean_path.endswith('/count_tokens'):
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            est_tokens = max(1, length // 4)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps({"input_tokens": est_tokens}).encode())
            return

        if not clean_path.endswith('/messages'):
            self.send_response(404)
            self.end_headers()
            return

        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length)
        
        try:
            req_data = json.loads(body)
        except Exception as e:
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": f"Malformed JSON: {e}"}}).encode())
            return

        provider_id = self.extract_provider_id()
        provider = get_provider(provider_id)
        if not provider and provider_id != "agy":
            self.send_response(404)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps({"type": "error", "error": {"type": "not_found_error", "message": f"Provider '{provider_id}' not found in providers.json"}}).encode())
            return

        # Route by protocol
        protocol = provider.get("protocol") if provider else "local-process"
        
        if protocol == "openai-chat":
            self.handle_openai_chat(provider, req_data)
        else:
            self.handle_agy(req_data)

    def handle_openai_chat(self, provider, req_data):
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key")
        api_key = get_provider_key(provider, auth_header)
        if not api_key:
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            key_name = provider.get('key_env', 'API_KEY')
            self.wfile.write(json.dumps({
                "type": "error",
                "error": {
                    "type": "authentication_error",
                    "message": f"Missing API key for {provider.get('name')}. Set {key_name} or run 'clagy key set {provider.get('id')}'"
                }
            }).encode())
            return

        target_model = req_data.get("model") or provider.get("default_model")
        if target_model.startswith("claude-"):
            target_model = provider.get("default_model")
            
        base_url = provider.get("base_url", "").rstrip("/")
        endpoint = f"{base_url}/chat/completions"
        openai_payload = anthropic_to_openai_chat(req_data, target_model)
        req_bytes = json.dumps(openai_payload).encode("utf-8")
        
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Accept": "text/event-stream" if openai_payload.get("stream") else "application/json"
        }
        
        http_req = urllib.request.Request(endpoint, data=req_bytes, headers=headers, method="POST")
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        
        try:
            upstream_resp = urllib.request.urlopen(http_req, timeout=120)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(json.dumps({
                "type": "error",
                "error": {"type": "api_error", "message": f"Upstream provider error ({e.code}): {err_body[:400]}"}
            }).encode())
            return
        except Exception as e:
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(json.dumps({
                "type": "error",
                "error": {"type": "api_error", "message": f"Failed to connect to upstream {endpoint}: {e}"}
            }).encode())
            return

        if openai_payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            
            self.send_sse_event('message_start', {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": target_model,
                    "content": [],
                    "stop_reason": None,
                    "usage": {"input_tokens": max(1, len(req_bytes)//4), "output_tokens": 0}
                }
            })
            
            block_idx = 0
            text_block_open = False
            tool_call_open = False
            accumulated_output = ""

            for line in upstream_resp:
                line = line.decode("utf-8", errors="ignore").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except Exception:
                    continue
                    
                choices = chunk.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                
                content = delta.get("content")
                if content:
                    accumulated_output += content
                    if not text_block_open:
                        self.send_sse_event('content_block_start', {
                            "type": "content_block_start",
                            "index": block_idx,
                            "content_block": {"type": "text", "text": ""}
                        })
                        text_block_open = True
                    self.send_sse_event('content_block_delta', {
                        "type": "content_block_delta",
                        "index": block_idx,
                        "delta": {"type": "text_delta", "text": content}
                    })
                    
                tool_calls = delta.get("tool_calls")
                if tool_calls:
                    if text_block_open:
                        self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": block_idx})
                        text_block_open = False
                        block_idx += 1
                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        fn_name = fn.get("name")
                        fn_args = fn.get("arguments")
                        if fn_name:
                            call_id = tc.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"
                            self.send_sse_event('content_block_start', {
                                "type": "content_block_start",
                                "index": block_idx,
                                "content_block": {"type": "tool_use", "id": call_id, "name": fn_name, "input": {}}
                            })
                            tool_call_open = True
                        if fn_args:
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": block_idx,
                                "delta": {"type": "input_json_delta", "partial_json": fn_args}
                            })
                            
            if text_block_open:
                self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": block_idx})
            elif tool_call_open:
                self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": block_idx})
            elif not accumulated_output:
                self.send_sse_event('content_block_start', {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
                self.send_sse_event('content_block_delta', {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " "}})
                self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": 0})
                
            self.send_sse_event('message_delta', {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use" if tool_call_open else "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": max(1, len(accumulated_output)//4)}
            })
            self.send_sse_event('message_stop', {"type": "message_stop"})
            self.end_chunks()
        else:
            resp_data = json.loads(upstream_resp.read().decode("utf-8"))
            choices = resp_data.get("choices", [{}])
            msg = choices[0].get("message", {})
            content_text = msg.get("content", "")
            content_blocks = [{"type": "text", "text": content_text or " "}]
            
            stop_reason = "end_turn"
            tool_calls = msg.get("tool_calls", [])
            if tool_calls:
                stop_reason = "tool_use"
                content_blocks = []
                if content_text:
                    content_blocks.append({"type": "text", "text": content_text})
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    args_parsed = {}
                    try:
                        args_parsed = json.loads(fn.get("arguments", "{}"))
                    except Exception:
                        pass
                    content_blocks.append({
                        "type": "tool_use",
                        "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:20]}",
                        "name": fn.get("name"),
                        "input": args_parsed
                    })
                    
            resp_body = {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": target_model,
                "content": content_blocks,
                "stop_reason": stop_reason,
                "usage": {
                    "input_tokens": max(1, len(req_bytes)//4),
                    "output_tokens": max(1, len(content_text)//4)
                }
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(json.dumps(resp_body).encode("utf-8"))

    def handle_agy(self, req_data):
        requested_model = req_data.get("model", DEFAULT_MODEL)
        target_model = resolve_agy_model(requested_model)
        system_prompt = req_data.get("system", "")
        messages = req_data.get("messages", [])
        tools = req_data.get("tools", [])
        stream = req_data.get("stream", True)

        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        prompt = format_anthropic_to_prompt(system_prompt, messages, tools)
        
        # Run agy in subprocess
        cmd = [
            AGY_BIN,
            "--model", target_model,
            "--input-format", "text",
            "--output-format", "stream-json",
            "--disable-slash-commands",
            "--dangerously-skip-permissions"
        ]
        if not any(target_model.endswith(s) for s in ("-high", "-medium", "-low")):
            cmd.extend(["--effort", "low"])

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1
            )
            proc.stdin.write(prompt)
            proc.stdin.close()
        except Exception as e:
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps({"type": "error", "error": {"type": "api_error", "message": f"Failed to spawn agy: {e}"}}).encode())
            return

        if stream:
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'close')
            self.end_headers()

            self.send_sse_event('message_start', {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": requested_model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": max(1, len(prompt)//4), "output_tokens": 0}
                }
            })

            full_text = ""
            total_output_tokens = 0

            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                    ev_type = event.get("event")
                    if ev_type == "step_update":
                        su = event.get("step_update", {})
                        delta = su.get("text_delta")
                        if delta:
                            full_text += delta
                    elif ev_type == "result":
                        res = event.get("result", {})
                        if res.get("response"):
                            full_text = res.get("response")
                        usage = res.get("usage", {})
                        total_output_tokens = usage.get("output_tokens", len(full_text)//4)
                except Exception:
                    pass

            proc.wait()
            
            tool_calls, clean_text = parse_tool_calls(full_text)
            block_idx = 0
            if clean_text or not tool_calls:
                self.send_sse_event('content_block_start', {
                    "type": "content_block_start",
                    "index": block_idx,
                    "content_block": {"type": "text", "text": ""}
                })
                self.send_sse_event('content_block_delta', {
                    "type": "content_block_delta",
                    "index": block_idx,
                    "delta": {"type": "text_delta", "text": clean_text or " "}
                })
                self.send_sse_event('content_block_stop', {
                    "type": "content_block_stop",
                    "index": block_idx
                })
                block_idx += 1

            if tool_calls:
                for tc in tool_calls:
                    call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                    self.send_sse_event('content_block_start', {
                        "type": "content_block_start",
                        "index": block_idx,
                        "content_block": {"type": "tool_use", "id": call_id, "name": tc["name"], "input": {}}
                    })
                    self.send_sse_event('content_block_delta', {
                        "type": "content_block_delta",
                        "index": block_idx,
                        "delta": {"type": "input_json_delta", "partial_json": json.dumps(tc["arguments"])}
                    })
                    self.send_sse_event('content_block_stop', {
                        "type": "content_block_stop",
                        "index": block_idx
                    })
                    block_idx += 1

                self.send_sse_event('message_delta', {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": max(1, total_output_tokens)}
                })
            else:
                self.send_sse_event('message_delta', {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": max(1, total_output_tokens)}
                })

            self.send_sse_event('message_stop', {"type": "message_stop"})
            self.end_chunks()
        else:
            full_text = ""
            total_output_tokens = 0
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                    ev_type = event.get("event")
                    if ev_type == "result":
                        res = event.get("result", {})
                        full_text = res.get("response", "")
                        usage = res.get("usage", {})
                        total_output_tokens = usage.get("output_tokens", len(full_text)//4)
                except Exception:
                    pass
            proc.wait()
            
            tool_calls, clean_text = parse_tool_calls(full_text)
            content_blocks = []
            stop_reason = "end_turn"
            
            if clean_text or not tool_calls:
                content_blocks.append({"type": "text", "text": clean_text or " "})
                
            if tool_calls:
                stop_reason = "tool_use"
                for tc in tool_calls:
                    content_blocks.append({
                        "type": "tool_use",
                        "id": f"toolu_{uuid.uuid4().hex[:20]}",
                        "name": tc["name"],
                        "input": tc["arguments"]
                    })
                    
            resp_body = {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": requested_model,
                "content": content_blocks,
                "stop_reason": stop_reason,
                "usage": {
                    "input_tokens": max(1, len(prompt)//4),
                    "output_tokens": max(1, total_output_tokens)
                }
            }
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps(resp_body).encode())

def is_port_listening(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(('127.0.0.1', port)) == 0

def main():
    parser = argparse.ArgumentParser(description="clagy bridge - Universal Multi-Provider Bridge for Claude Code")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to listen on (default: {DEFAULT_PORT})")
    parser.add_argument("--daemon", action="store_true", help="Run server as a daemon process")
    parser.add_argument("--stop", action="store_true", help="Stop existing daemon")
    parser.add_argument("--status", action="store_true", help="Check server status")
    args = parser.parse_args()

    pid_file = os.path.expanduser("~/.claude-agy/clagy.pid")
    os.makedirs(os.path.dirname(pid_file), exist_ok=True)

    if args.status:
        if is_port_listening(args.port):
            print(f"clagy bridge is RUNNING on port {args.port}.")
            sys.exit(0)
        else:
            print(f"clagy bridge is STOPPED.")
            sys.exit(1)

    if args.stop:
        if os.path.exists(pid_file):
            try:
                pid = int(open(pid_file).read().strip())
                os.kill(pid, 15)
                print(f"Stopped clagy daemon (PID {pid}).")
            except Exception as e:
                print(f"Failed to kill PID: {e}")
            try:
                os.unlink(pid_file)
            except Exception:
                pass
        sys.exit(0)

    if is_port_listening(args.port):
        print(f"clagy bridge is already listening on port {args.port}.")
        sys.exit(0)

    with open(pid_file, "w") as f:
        f.write(str(os.getpid()))

    server = ThreadedHTTPServer(('127.0.0.1', args.port), ClagyHandler)
    print(f"clagy bridge listening on http://127.0.0.1:{args.port}...")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if os.path.exists(pid_file):
            try:
                os.unlink(pid_file)
            except Exception:
                pass

if __name__ == "__main__":
    main()

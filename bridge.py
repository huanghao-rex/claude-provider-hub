#!/usr/bin/env python3
"""
clhub bridge - Universal Multi-Provider Gateway Daemon for Anthropic Claude Code CLI.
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
TOKEN_FILE = os.path.expanduser("~/.claude-agy/bridge_token")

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

def get_or_create_bridge_token():
    os.makedirs(os.path.dirname(TOKEN_FILE), mode=0o700, exist_ok=True)
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                t = f.read().strip()
                if len(t) >= 16:
                    return t
        except Exception:
            pass
    token = f"clhub_tok_{uuid.uuid4().hex}"
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    return token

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
    bridge_token = get_or_create_bridge_token()
    # If client passed an actual token in Authorization header
    if auth_header:
        token = auth_header.replace("Bearer ", "").strip()
        if token and token != bridge_token and not token.startswith("clhub-") and not token.startswith("clagy-"):
            return token
    # Check env vars
    key_env = provider.get("key_env")
    if key_env and os.environ.get(key_env):
        return os.environ.get(key_env)
    alt_env = provider.get("alt_env")
    if alt_env and os.environ.get(alt_env):
        return os.environ.get(alt_env)
    # Check stored key file ~/.config/clhub/keys/<provider_id> first
    key_file = os.path.expanduser(f"~/.config/clhub/keys/{provider.get('id')}")
    if os.path.exists(key_file) and os.path.getsize(key_file) > 0:
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                k = f.read().strip()
                if k:
                    return k
        except Exception:
            pass
    # Fallback to ~/.config/clagy/keys/<provider_id>
    old_key_file = os.path.expanduser(f"~/.config/clagy/keys/{provider.get('id')}")
    if os.path.exists(old_key_file) and os.path.getsize(old_key_file) > 0:
        try:
            with open(old_key_file, "r", encoding="utf-8") as f:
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
        parts.append(f"{json.dumps(tools, indent=2)}\n")
    
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        
        if isinstance(content, list):
            text_blocks = []
            for b in content:
                if isinstance(b, dict):
                    if b.get("type") == "text":
                        text_blocks.append(b.get("text", ""))
                    elif b.get("type") == "tool_use":
                        tool_call_obj = {
                            "name": b.get("name"),
                            "arguments": b.get("input", {})
                        }
                        text_blocks.append(f"<tool_call>\n{json.dumps(tool_call_obj)}\n</tool_call>")
                    elif b.get("type") == "tool_result":
                        content_val = b.get("content", "")
                        if isinstance(content_val, list):
                            content_val = "\n".join(item.get("text", "") for item in content_val if isinstance(item, dict))
                        text_blocks.append(f"=== Tool Result ({b.get('tool_use_id', '')}) ===\n{content_val}")
            content_str = "\n".join(text_blocks)
        else:
            content_str = str(content)
            
        role_label = "User" if role == "user" else "Assistant"
        parts.append(f"{role_label}: {content_str}\n")
        
    parts.append("Assistant: ")
    return "\n".join(parts)

def parse_tool_calls(text):
    tool_calls = []
    clean_text = text
    matches = re.findall(r'<tool_call>(.*?)</tool_call>', text, re.DOTALL)
    for m in matches:
        clean_text = clean_text.replace(f"<tool_call>{m}</tool_call>", "").strip()
        try:
            data = json.loads(m.strip())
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
            tool_calls = []
            tool_results = []
            for b in content:
                if isinstance(b, dict):
                    b_type = b.get("type")
                    if b_type == "text":
                        text_blocks.append(b.get("text", ""))
                    elif b_type == "tool_use":
                        tool_calls.append({
                            "id": b.get("id"),
                            "type": "function",
                            "function": {
                                "name": b.get("name"),
                                "arguments": json.dumps(b.get("input", {}))
                            }
                        })
                    elif b_type == "tool_result":
                        content_val = b.get("content", "")
                        if isinstance(content_val, list):
                            content_val = "\n".join(item.get("text", "") for item in content_val if isinstance(item, dict))
                        tool_results.append({
                            "role": "tool",
                            "tool_call_id": b.get("tool_use_id", ""),
                            "content": str(content_val)
                        })
            if role == "assistant":
                m = {"role": "assistant"}
                text = "\n".join(text_blocks).strip()
                if text:
                    m["content"] = text
                else:
                    m["content"] = None
                if tool_calls:
                    m["tool_calls"] = tool_calls
                messages.append(m)
            elif role == "user":
                if tool_results:
                    for tr in tool_results:
                        messages.append(tr)
                if text_blocks:
                    messages.append({"role": "user", "content": "\n".join(text_blocks)})
            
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
        
    return payload

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

class ClagyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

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
        header_p = self.headers.get("x-target-provider") or self.headers.get("x-clhub-provider") or self.headers.get("x-clagy-provider")
        if header_p:
            return header_p
        return "agy"

    def check_security(self):
        # 1. Host header validation (must be localhost or 127.0.0.1)
        host = self.headers.get("Host", "")
        host_name = host.split(":")[0].strip().lower()
        if host_name not in ("127.0.0.1", "localhost"):
            self.send_error_json(403, "forbidden", f"Forbidden Host header '{host}'. Bridge only binds to local loopback.")
            return False
            
        # 2. Origin validation (prevent DNS rebinding / unauthorized cross-origin requests)
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if origin:
            m = re.match(r'^https?://([^/:]+)', origin)
            if m:
                origin_host = m.group(1).lower()
                if origin_host not in ("127.0.0.1", "localhost"):
                    self.send_error_json(403, "forbidden", f"Forbidden Origin '{origin}'. Cross-origin access denied.")
                    return False
        return True

    def send_error_json(self, status_code, err_type, message):
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(json.dumps({
            "type": "error",
            "error": {"type": err_type, "message": message}
        }).encode())

    def do_GET(self):
        if not self.check_security():
            return
            
        clean_path = self.path.split('?')[0]
        if clean_path in ('/health', '/v1/health') or clean_path.endswith('/health'):
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            providers = [p.get("id") for p in load_providers()]
            self.wfile.write(json.dumps({
                "status": "clhub",
                "version": "2.1",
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

        self.send_error_json(404, "not_found_error", "Not found.")

    def do_POST(self):
        if not self.check_security():
            return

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
            self.send_error_json(404, "not_found_error", "Endpoint not found.")
            return

        # Authenticate local request
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key") or ""
        token = auth_header.replace("Bearer ", "").strip()
        bridge_token = get_or_create_bridge_token()

        provider_id = self.extract_provider_id()
        provider = get_provider(provider_id)

        # Provider existence check
        if not provider and provider_id != "agy":
            self.send_error_json(404, "not_found_error", f"Provider '{provider_id}' not found in providers.json registry.")
            return

        protocol = provider.get("protocol") if provider else "local-process"

        # Routing check: Fail closed if client routes native Anthropic / Codex through local bridge
        if protocol not in ("local-process", "openai-chat"):
            self.send_error_json(400, "invalid_request_error", 
                f"Provider '{provider_id}' uses protocol '{protocol}', which connects directly via native HTTPS or external subscription. Do not route through the local bridge daemon.")
            return

        # Validate authorization token
        is_authed = False
        if token == bridge_token:
            is_authed = True
        elif provider and protocol == "openai-chat":
            provider_key = get_provider_key(provider, auth_header)
            if token and token == provider_key:
                is_authed = True

        if not is_authed:
            self.send_error_json(401, "authentication_error", "Unauthorized: Valid local bridge session token or provider API key required.")
            return

        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length)
        
        try:
            req_data = json.loads(body)
        except Exception as e:
            self.send_error_json(400, "invalid_request_error", f"Malformed JSON: {e}")
            return

        if protocol == "openai-chat":
            self.handle_openai_chat(provider, req_data)
        else:
            self.handle_agy(req_data)

    def handle_openai_chat(self, provider, req_data):
        auth_header = self.headers.get("Authorization") or self.headers.get("x-api-key")
        api_key = get_provider_key(provider, auth_header)
        if not api_key:
            key_name = provider.get('key_env', 'API_KEY')
            self.send_error_json(401, "authentication_error", 
                f"Missing API key for {provider.get('name')}. Set ${key_name} or run 'clhub key set {provider.get('id')}'.")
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
            err_body = e.read().decode('utf-8', errors='ignore')
            self.send_error_json(e.code, "api_error", f"Upstream error ({e.code}): {err_body}")
            return
        except Exception as e:
            self.send_error_json(502, "api_error", f"Upstream connection failed: {e}")
            return

        if openai_payload.get("stream"):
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
                    "model": target_model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0}
                }
            })

            active_tools = {}
            next_block_idx = 0
            text_block_idx = None
            text_block_open = False
            open_tool_blocks = set()
            accumulated_output = ""
            final_stop_reason = "end_turn"

            for line in upstream_resp:
                line_str = line.decode('utf-8', errors='ignore').strip()
                if not line_str.startswith("data: "):
                    continue
                data_str = line_str[6:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except Exception:
                    continue

                choices = chunk.get("choices", [])
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta", {})
                
                content = delta.get("content")
                if content:
                    accumulated_output += content
                    if not text_block_open:
                        text_block_idx = next_block_idx
                        next_block_idx += 1
                        self.send_sse_event('content_block_start', {
                            "type": "content_block_start",
                            "index": text_block_idx,
                            "content_block": {"type": "text", "text": ""}
                        })
                        text_block_open = True
                    self.send_sse_event('content_block_delta', {
                        "type": "content_block_delta",
                        "index": text_block_idx,
                        "delta": {"type": "text_delta", "text": content}
                    })
                    
                tool_calls = delta.get("tool_calls")
                if tool_calls:
                    if text_block_open:
                        self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": text_block_idx})
                        text_block_open = False
                    for tc in tool_calls:
                        tc_idx = tc.get("index", 0)
                        if tc_idx not in active_tools:
                            b_idx = next_block_idx
                            next_block_idx += 1
                            call_id = tc.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"
                            fn_name = tc.get("function", {}).get("name", "tool")
                            active_tools[tc_idx] = {
                                "block_idx": b_idx,
                                "id": call_id,
                                "name": fn_name
                            }
                            open_tool_blocks.add(b_idx)
                            self.send_sse_event('content_block_start', {
                                "type": "content_block_start",
                                "index": b_idx,
                                "content_block": {"type": "tool_use", "id": call_id, "name": fn_name, "input": {}}
                            })
                        else:
                            if tc.get("id"):
                                active_tools[tc_idx]["id"] = tc.get("id")
                            if tc.get("function", {}).get("name"):
                                active_tools[tc_idx]["name"] = tc.get("function", {}).get("name")
                        
                        fn_args = tc.get("function", {}).get("arguments")
                        if fn_args:
                            accumulated_output += fn_args
                            b_idx = active_tools[tc_idx]["block_idx"]
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": b_idx,
                                "delta": {"type": "input_json_delta", "partial_json": fn_args}
                            })

                finish_reason = choice.get("finish_reason")
                if finish_reason:
                    if finish_reason == "length":
                        final_stop_reason = "max_tokens"
                    elif finish_reason in ("tool_calls", "function_call"):
                        final_stop_reason = "tool_use"
                    elif finish_reason == "stop":
                        final_stop_reason = "end_turn"
                    else:
                        final_stop_reason = "end_turn"

            if text_block_open:
                self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": text_block_idx})
            for b_idx in sorted(open_tool_blocks):
                self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": b_idx})
            if not accumulated_output and not active_tools:
                self.send_sse_event('content_block_start', {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
                self.send_sse_event('content_block_delta', {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": " "}})
                self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": 0})
                
            self.send_sse_event('message_delta', {
                "type": "message_delta",
                "delta": {"stop_reason": final_stop_reason, "stop_sequence": None},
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
                    "input_tokens": 1,
                    "output_tokens": max(1, len(content_text)//4)
                }
            }
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps(resp_body).encode())

    def handle_agy(self, req_data):
        requested_model = req_data.get("model", DEFAULT_MODEL)
        agy_model = resolve_agy_model(requested_model)
        stream = req_data.get("stream", True)
        
        prompt = format_anthropic_to_prompt(
            req_data.get("system"),
            req_data.get("messages", []),
            req_data.get("tools")
        )
        
        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        
        agy_bin = AGY_BIN if os.path.exists(AGY_BIN) else "agy"
        cmd = [
            agy_bin,
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--model", agy_model,
            "--input-format", "text",
            "--output-format", "stream-json"
        ]
        if not any(agy_model.endswith(s) for s in ("-high", "-medium", "-low")):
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
            self.send_error_json(502, "api_error", f"Failed to spawn agy binary: {e}")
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
            block_started = False
            block_idx = 0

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
                            if not block_started:
                                self.send_sse_event('content_block_start', {
                                    "type": "content_block_start",
                                    "index": block_idx,
                                    "content_block": {"type": "text", "text": ""}
                                })
                                block_started = True
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": block_idx,
                                "delta": {"type": "text_delta", "text": delta}
                            })
                    elif ev_type == "result":
                        res = event.get("result", {})
                        if res.get("response") and not full_text:
                            full_text = res.get("response")
                            if not block_started:
                                self.send_sse_event('content_block_start', {
                                    "type": "content_block_start",
                                    "index": block_idx,
                                    "content_block": {"type": "text", "text": ""}
                                })
                                block_started = True
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": block_idx,
                                "delta": {"type": "text_delta", "text": full_text}
                            })
                        usage = res.get("usage", {})
                        total_output_tokens = usage.get("output_tokens", len(full_text)//4)
                except Exception:
                    pass

            proc.wait()
            
            if proc.returncode != 0:
                err_msg = proc.stderr.read().strip() if proc.stderr else ""
                self.send_sse_event('error', {
                    "type": "error",
                    "error": {"type": "api_error", "message": f"Subprocess exited with code {proc.returncode}: {err_msg or 'Execution failed'}"}
                })
                self.end_chunks()
                return

            if block_started:
                self.send_sse_event('content_block_stop', {
                    "type": "content_block_stop",
                    "index": block_idx
                })
            else:
                self.send_sse_event('content_block_start', {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""}
                })
                self.send_sse_event('content_block_delta', {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": full_text or " "}
                })
                self.send_sse_event('content_block_stop', {
                    "type": "content_block_stop",
                    "index": 0
                })

            self.send_sse_event('message_delta', {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": max(1, total_output_tokens or len(full_text)//4)}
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
            
            if proc.returncode != 0:
                err_msg = proc.stderr.read().strip() if proc.stderr else ""
                self.send_error_json(502, "api_error", f"Subprocess exited with code {proc.returncode}: {err_msg or 'Execution failed'}")
                return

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

def check_server_health(port):
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read().decode())
            return data.get("status") in ("clhub", "clagy")
    except Exception:
        return False

def main():
    parser = argparse.ArgumentParser(description="clhub bridge - Universal Multi-Provider Gateway for Claude Code")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port to listen on (default: {DEFAULT_PORT})")
    parser.add_argument("--daemon", action="store_true", help="Run server as a daemon process")
    parser.add_argument("--stop", action="store_true", help="Stop existing daemon on specified port")
    parser.add_argument("--status", action="store_true", help="Check server status on specified port")
    args = parser.parse_args()

    pid_file = os.path.expanduser(f"~/.claude-agy/bridge_{args.port}.pid")
    os.makedirs(os.path.dirname(pid_file), mode=0o700, exist_ok=True)

    if args.status:
        if check_server_health(args.port):
            print(f"clhub bridge is RUNNING and healthy on port {args.port}.")
            sys.exit(0)
        else:
            print(f"clhub bridge is NOT running or unhealthy on port {args.port}.")
            sys.exit(1)

    if args.stop:
        stopped = False
        if os.path.exists(pid_file):
            try:
                with open(pid_file, "r") as f:
                    pid = int(f.read().strip())
                os.kill(pid, 15)
                print(f"Stopped clhub daemon on port {args.port} (PID {pid}).")
                stopped = True
            except Exception as e:
                print(f"Process kill result: {e}")
            try:
                os.unlink(pid_file)
            except Exception:
                pass
        if not stopped and check_server_health(args.port):
            print(f"Warning: port {args.port} is responding to health checks, but no matching pid file found.")
        sys.exit(0)

    if check_server_health(args.port):
        print(f"clhub bridge is already running and healthy on port {args.port}.")
        sys.exit(0)

    # Initialize local bridge session auth token
    get_or_create_bridge_token()

    with open(pid_file, "w") as f:
        f.write(str(os.getpid()))

    server = ThreadedHTTPServer(('127.0.0.1', args.port), ClagyHandler)
    print(f"clhub bridge listening on http://127.0.0.1:{args.port}...")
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

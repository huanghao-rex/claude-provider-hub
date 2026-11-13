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
import signal
import select
import selectors
import tempfile
import shutil
import fcntl
import hashlib
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

DEFAULT_PORT = 58488
DEFAULT_MODEL = "gemini-3.8-flash-high"
AGY_BIN = os.path.expanduser("~/.local/bin/agy")
PROVIDERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "providers.json")
TOKEN_FILE = os.path.expanduser("~/.claude-agy/bridge_token")
with open(__file__, "rb") as _source:
    BRIDGE_FINGERPRINT = hashlib.sha256(_source.read()).hexdigest()

# Map standard Claude models to AGY models
AGY_MODEL_MAP = {
    # Direct Gemini models
    "gemini-3.8-flash": "gemini-3.8-flash-high",
    "gemini-3.8-flash-high": "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium": "gemini-3.8-flash-medium",
    "gemini-4-argon": "gemini-4-argon-high",
    "gemini-4-argon-high": "gemini-4-argon-high",
    # Claude aliases & compatibility mapping
    "claude-sonnet-4-6": "gemini-3.8-flash-high",
    "claude-3-7-sonnet": "gemini-3.8-flash-high",
    "claude-3-5-sonnet": "gemini-3.8-flash-high",
    "claude-3-5-sonnet-20241022": "gemini-3.8-flash-high",
    "claude-opus-4-6": "gemini-4-argon-high",
    "claude-opus-4-6-thinking": "gemini-4-argon-high",
    "claude-3-opus": "gemini-4-argon-high",
    "claude-3-opus-20240229": "gemini-4-argon-high",
    "claude-haiku-4-5": "gemini-3.8-flash-high",
    "claude-haiku-4-5-20251001": "gemini-3.8-flash-high",
    "claude-3-haiku-20240307": "gemini-3.8-flash-high",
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
    if not requested_model or not isinstance(requested_model, str):
        raise ValueError("Model name must be a non-empty string")
    key = requested_model.strip()
    if key in AGY_MODEL_MAP:
        return AGY_MODEL_MAP[key]
    base_key = re.sub(r'\[\w+\]$', '', key)
    if base_key in AGY_MODEL_MAP:
        return AGY_MODEL_MAP[base_key]
    if base_key.endswith("-thinking") and base_key[:-9] in AGY_MODEL_MAP:
        return AGY_MODEL_MAP[base_key[:-9]]
    if key.startswith("gemini-"):
        return key
    raise ValueError(f"Unknown or unsupported model '{requested_model}' for Google Antigravity bridge")

def parse_quota_reset_seconds(text):
    """Extract the reset duration from an Antigravity quota error."""
    m = re.search(r"Resets in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", text or "")
    if not m or not any(m.groups()):
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds

def describe_agy_failure(stderr_text, model, returncode):
    """Translate agy subprocess failures into actionable HTTP errors.

    Antigravity reports quota exhaustion as a 429 inside the CLI output; without
    this translation the bridge surfaced it as a generic 502 subprocess error and
    hid the reset time from the user.
    """
    raw = (stderr_text or "").strip()
    payload = {}
    m = re.search(r"AGY_ERROR:\s*(\{[^\n]*\})", raw)
    if m:
        try:
            payload = json.loads(m.group(1))
        except Exception:
            payload = {}

    code = payload.get("error_code")
    try:
        status = int(code)
    except (TypeError, ValueError):
        status = 502

    if status == 429 or "RESOURCE_EXHAUSTED" in raw or "quota reached" in raw.lower():
        status = 429
        detail = payload.get("short_error") or next(iter(raw.splitlines()), "quota exceeded")
        reset_seconds = parse_quota_reset_seconds(raw)
        reset_at = ""
        if reset_seconds is not None:
            reset_at = time.strftime(" (~%Y-%m-%d %H:%M %Z)", time.localtime(time.time() + reset_seconds))
        return status, (
            f"Antigravity quota exhausted (HTTP 429) for model '{model}': {detail}{reset_at} "
            "Wait until the reset, or explicitly select another available model with /model. "
            "The bridge will not silently change models."
        )

    if not raw:
        raw = "Execution failed"
    return status, f"Antigravity subprocess exited with code {returncode}: {raw[:1000]}"


class AgyFailure(Exception):
    def __init__(self, status, message, retry_after=None, hard_quota=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.hard_quota = hard_quota


def quota_state_path():
    return os.environ.get("CLHUB_AGY_STATE_FILE", os.path.expanduser("~/.claude-agy/quota.json"))


def read_quota_state():
    try:
        with open(quota_state_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        raise ValueError("Invalid AGY quota state; restore quota.json.bak or inspect quota.json")
    return data["models"]


def cached_quota_failure(model):
    entry = read_quota_state().get(model)
    if entry:
        remaining = int(entry["reset_at"] - time.time() + 0.999)
        if remaining > 0:
            reset = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(entry["reset_at"]))
            return AgyFailure(429, f"Antigravity quota exhausted for model '{model}'; resets at {reset}. "
                              "No upstream request was sent. Wait for reset or explicitly choose another model with /model.",
                              remaining, True)
    return None


def remember_quota_failure(model, seconds):
    """Persist only model/reset time, with a lock, backup and atomic replacement."""
    path = os.path.abspath(quota_state_path())
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    lock_fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        models = read_quota_state()
        now = time.time()
        models = {k: v for k, v in models.items() if v["reset_at"] > now}
        models[model] = {"reset_at": now + seconds}
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak")
        fd, tmp = tempfile.mkstemp(prefix=".quota-", dir=parent)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"models": models}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def agy_process_events(proc, prompt, connection, timeout_max, timeout_inactivity):
    """Pump all three binary pipes without blocking the timeout/cancellation loop.

    select() on TextIOWrapper misses prefetched lines, readline() blocks on partial
    lines, and an undrained stderr pipe can stop the child. Use raw nonblocking IO
    for stdin, stdout and stderr together; cap retained diagnostic output.
    """
    start = last_activity = last_ping = time.monotonic()
    ping_interval = max(0.05, float(os.environ.get("CLHUB_AGY_PING_INTERVAL", "10")))
    pending = memoryview(prompt.encode("utf-8"))
    stdout = bytearray()
    stderr = bytearray()
    result_error = None
    with selectors.DefaultSelector() as sel:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(pipe.fileno(), False)
        sel.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
        sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, "stderr")
        while sel.get_map() or proc.poll() is None:
            now = time.monotonic()
            if is_client_disconnected(connection):
                raise BrokenPipeError("Client disconnected")
            if now - start >= timeout_max:
                raise TimeoutError(f"Subprocess exceeded execution timeout of {timeout_max}s")
            if now - last_activity >= timeout_inactivity:
                raise TimeoutError(f"Subprocess inactive for more than {timeout_inactivity}s")
            if now - last_ping >= ping_interval:
                yield None
                last_ping = now
            wait = max(0, min(0.1, timeout_max - (now - start),
                              timeout_inactivity - (now - last_activity), ping_interval - (now - last_ping)))
            for key, _ in sel.select(wait):
                pipe = key.fileobj
                if key.data == "stdin":
                    try:
                        if pending:
                            pending = pending[os.write(pipe.fileno(), pending[:65536]):]
                    except BrokenPipeError:
                        pending = memoryview(b"")
                    if not pending:
                        sel.unregister(pipe)
                        pipe.close()
                    continue
                try:
                    chunk = os.read(pipe.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    sel.unregister(pipe)
                    pipe.close()
                if key.data == "stderr":
                    stderr.extend(chunk)
                    del stderr[:-16384]
                    continue
                if chunk:
                    last_activity = time.monotonic()
                    stdout.extend(chunk)
                if len(stdout) > 8 * 1024 * 1024:
                    raise AgyFailure(502, "AGY emitted a JSON line exceeding the 8 MiB limit")
                while b"\n" in stdout or (not chunk and stdout):
                    line, _, rest = stdout.partition(b"\n")
                    stdout = bytearray(rest)
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    result = event.get("result", {})
                    if event.get("event") == "error":
                        result_error = str(event.get("error", event))
                    elif event.get("event") == "result" and isinstance(result, dict):
                        status = str(result.get("status", "SUCCESS")).upper()
                        if status not in ("SUCCESS", "OK") or result.get("is_error"):
                            result_error = str(result.get("error") or result.get("response") or status)
                    yield event
        proc.wait(timeout=0.1)
    if proc.returncode != 0 or result_error:
        raw = stderr.decode("utf-8", errors="replace") or result_error or "Execution failed"
        status, message = describe_agy_failure(raw, "requested model", proc.returncode)
        seconds = parse_quota_reset_seconds(raw)
        # Long quota resets must not be retried as transient rate limits.
        hard = status == 429 and seconds is not None and seconds > 60
        failure = AgyFailure(status, message, seconds, hard)
        failure.raw = raw
        raise failure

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

def kill_process_tree(proc):
    if proc is None:
        return
    try:
        # Every caller spawns with start_new_session=True. The group can outlive
        # its leader, so poll()/getpgid(leader) cannot gate descendant cleanup.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        try:
            proc.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    except Exception:
        pass
    finally:
        for stream_f in (getattr(proc, 'stdin', None), getattr(proc, 'stdout', None), getattr(proc, 'stderr', None)):
            if stream_f and not getattr(stream_f, 'closed', True):
                try:
                    stream_f.close()
                except Exception:
                    pass

def is_client_disconnected(sock):
    if sock is None:
        return True
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if r:
            data = sock.recv(1, socket.MSG_PEEK)
            if not data:
                return True
    except Exception:
        return True
    return False

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        ex_type, ex_val, _ = sys.exc_info()
        if ex_type in (BrokenPipeError, ConnectionResetError) or (isinstance(ex_val, socket.error) and getattr(ex_val, 'errno', None) == 32):
            return
        super().handle_error(request, client_address)

class ClagyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, socket.error):
            self.close_connection = True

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

    def send_error_json(self, status_code, err_type, message, retry_after=None, should_retry=None):
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Connection', 'close')
        if retry_after is not None:
            self.send_header('Retry-After', str(max(1, int(retry_after))))
        if should_retry is not None:
            self.send_header('x-should-retry', 'true' if should_retry else 'false')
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
                "version": "2.2",
                "fingerprint": BRIDGE_FINGERPRINT,
                "pid": os.getpid(),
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
                    except (BrokenPipeError, ConnectionResetError, socket.error):
                        raise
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
        requested_model = req_data.get("model", "")
        if not requested_model:
            self.send_error_json(400, "invalid_request_error", "Missing required 'model' parameter")
            return
        try:
            agy_model = resolve_agy_model(requested_model)
        except ValueError as err:
            self.send_error_json(400, "invalid_request_error", str(err))
            return
        try:
            blocked = cached_quota_failure(agy_model)
        except (ValueError, OSError, KeyError, TypeError) as err:
            self.send_error_json(503, "api_error", f"Cannot read AGY quota state: {err}", should_retry=False)
            return
        if blocked:
            self.log_message("AGY quota cooldown: model=%s remaining=%ss upstream=not_called", agy_model, blocked.retry_after)
            self.send_error_json(429, "rate_limit_error", str(blocked), blocked.retry_after, False)
            return
        # Anthropic Messages defaults to JSON. Auto-mode classifier calls omit
        # stream; returning SSE makes the non-streaming SDK wait/retry instead
        # of receiving the safety verdict. Main chat explicitly sends true.
        stream = req_data.get("stream", False)
        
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

        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True
            )
        except Exception as e:
            self.send_error_json(502, "api_error", f"Failed to spawn agy binary: {e}")
            if proc is not None:
                kill_process_tree(proc)
            return

        timeout_max = int(os.environ.get("CLHUB_AGY_TIMEOUT", "300"))
        timeout_inactivity = int(os.environ.get("CLHUB_AGY_INACTIVITY_TIMEOUT", "120"))

        try:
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

                # Streaming block tracking
                next_block_idx = 0
                text_block_idx = None
                text_block_open = False
                tool_calls_emitted = []
                pending_stream_text = ""

                tool_call_tag = "<tool_call>"

                for event in agy_process_events(proc, prompt, self.connection, timeout_max, timeout_inactivity):
                    if event is None:
                        self.send_sse_event('ping', {"type": "ping"})
                        continue
                    try:
                        ev_type = event.get("event")
                        new_delta = ""
                        if ev_type == "step_update":
                            su = event.get("step_update", {})
                            delta = su.get("text_delta")
                            if delta:
                                new_delta = delta
                        elif ev_type == "result":
                            res = event.get("result", {})
                            if res.get("response") and not full_text:
                                new_delta = res.get("response")
                            usage = res.get("usage", {})
                            total_output_tokens = usage.get("output_tokens", 0)

                        if new_delta:
                            full_text += new_delta
                            pending_stream_text += new_delta

                            # Process pending_stream_text for tool_call tags
                            while True:
                                if tool_call_tag in pending_stream_text:
                                    pre_text, post_tag = pending_stream_text.split(tool_call_tag, 1)
                                    if pre_text:
                                        if not text_block_open and text_block_idx is None:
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
                                            "delta": {"type": "text_delta", "text": pre_text}
                                        })
                                    if text_block_open:
                                        self.send_sse_event('content_block_stop', {
                                            "type": "content_block_stop",
                                            "index": text_block_idx
                                        })
                                        text_block_open = False
                                        text_block_idx = None

                                    close_tag = "</tool_call>"
                                    if close_tag in post_tag:
                                        tc_json_str, after_close = post_tag.split(close_tag, 1)
                                        pending_stream_text = after_close
                                        try:
                                            tc_obj = json.loads(tc_json_str.strip())
                                            tc_name = tc_obj.get("name")
                                            tc_args = tc_obj.get("arguments", {})
                                            if tc_name:
                                                b_idx = next_block_idx
                                                next_block_idx += 1
                                                call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                                                self.send_sse_event('content_block_start', {
                                                    "type": "content_block_start",
                                                    "index": b_idx,
                                                    "content_block": {"type": "tool_use", "id": call_id, "name": tc_name, "input": {}}
                                                })
                                                self.send_sse_event('content_block_delta', {
                                                    "type": "content_block_delta",
                                                    "index": b_idx,
                                                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(tc_args)}
                                                })
                                                self.send_sse_event('content_block_stop', {
                                                    "type": "content_block_stop",
                                                    "index": b_idx
                                                })
                                                tool_calls_emitted.append({"name": tc_name, "arguments": tc_args})
                                        except Exception:
                                            pass
                                        continue
                                    else:
                                        pending_stream_text = tool_call_tag + post_tag
                                        break
                                else:
                                    hold_back = 0
                                    for i in range(len(tool_call_tag) - 1, 0, -1):
                                        if pending_stream_text.endswith(tool_call_tag[:i]):
                                            hold_back = i
                                            break
                                    if hold_back > 0:
                                        emit_text = pending_stream_text[:-hold_back]
                                        pending_stream_text = pending_stream_text[-hold_back:]
                                    else:
                                        emit_text = pending_stream_text
                                        pending_stream_text = ""

                                    if emit_text:
                                        if not text_block_open and text_block_idx is None:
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
                                            "delta": {"type": "text_delta", "text": emit_text}
                                        })
                                    break
                    except (BrokenPipeError, ConnectionResetError, socket.error):
                        raise
                    except Exception:
                        pass

                if not full_text.strip():
                    raise AgyFailure(502, "AGY exited without an assistant response")

                if pending_stream_text:
                    tcs, clean_remainder = parse_tool_calls(pending_stream_text)
                    if tcs:
                        if text_block_open:
                            self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": text_block_idx})
                            text_block_open = False
                            text_block_idx = None
                        for tc in tcs:
                            b_idx = next_block_idx
                            next_block_idx += 1
                            call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                            self.send_sse_event('content_block_start', {
                                "type": "content_block_start",
                                "index": b_idx,
                                "content_block": {"type": "tool_use", "id": call_id, "name": tc["name"], "input": {}}
                            })
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": b_idx,
                                "delta": {"type": "input_json_delta", "partial_json": json.dumps(tc["arguments"])}
                            })
                            self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": b_idx})
                            tool_calls_emitted.append(tc)
                    elif clean_remainder:
                        if not text_block_open and text_block_idx is None:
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
                            "delta": {"type": "text_delta", "text": clean_remainder}
                        })

                if text_block_open:
                    self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": text_block_idx})
                    text_block_open = False
                    text_block_idx = None

                if not tool_calls_emitted:
                    tcs, _ = parse_tool_calls(full_text)
                    if tcs:
                        for tc in tcs:
                            b_idx = next_block_idx
                            next_block_idx += 1
                            call_id = f"toolu_{uuid.uuid4().hex[:20]}"
                            self.send_sse_event('content_block_start', {
                                "type": "content_block_start",
                                "index": b_idx,
                                "content_block": {"type": "tool_use", "id": call_id, "name": tc["name"], "input": {}}
                            })
                            self.send_sse_event('content_block_delta', {
                                "type": "content_block_delta",
                                "index": b_idx,
                                "delta": {"type": "input_json_delta", "partial_json": json.dumps(tc["arguments"])}
                            })
                            self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": b_idx})
                            tool_calls_emitted.append(tc)

                if next_block_idx == 0:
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
                    self.send_sse_event('content_block_stop', {"type": "content_block_stop", "index": 0})

                stop_reason = "tool_use" if tool_calls_emitted else "end_turn"
                self.send_sse_event('message_delta', {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": {"output_tokens": max(1, total_output_tokens or len(full_text)//4)}
                })
                self.send_sse_event('message_stop', {"type": "message_stop"})
                self.end_chunks()
            else:
                full_text = ""
                total_output_tokens = 0

                for event in agy_process_events(proc, prompt, self.connection, timeout_max, timeout_inactivity):
                    if event is None:
                        continue
                    try:
                        ev_type = event.get("event")
                        if ev_type == "result":
                            res = event.get("result", {})
                            if res.get("response"):
                                full_text = res["response"]
                            usage = res.get("usage", {})
                            total_output_tokens = usage.get("output_tokens", len(full_text)//4)
                        elif ev_type == "step_update":
                            delta = event.get("step_update", {}).get("text_delta")
                            if delta:
                                full_text += delta
                    except (BrokenPipeError, ConnectionResetError, socket.error):
                        raise
                    except Exception:
                        pass

                if not full_text.strip():
                    raise AgyFailure(502, "AGY exited without an assistant response")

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
                        "output_tokens": max(1, total_output_tokens or len(full_text)//4)
                    }
                }
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(json.dumps(resp_body).encode())
        except AgyFailure as failure:
            self.log_message("AGY failure: model=%s status=%s hard_quota=%s retry_after=%s",
                             agy_model, failure.status, failure.hard_quota, failure.retry_after)
            if failure.hard_quota:
                try:
                    remember_quota_failure(agy_model, failure.retry_after)
                except (OSError, ValueError, KeyError, TypeError) as err:
                    failure = AgyFailure(503, f"Cannot persist AGY quota cooldown: {err}")
            raw = getattr(failure, 'raw', None)
            message = describe_agy_failure(raw, agy_model, proc.returncode)[1] if raw else str(failure)
            err_type = "rate_limit_error" if failure.status == 429 else "api_error"
            try:
                if stream:
                    self.send_sse_event('error', {"type": "error", "error": {"type": err_type, "message": message}})
                    self.end_chunks()
                else:
                    self.send_error_json(failure.status, err_type, message, failure.retry_after,
                                         False if failure.hard_quota else None)
            except (BrokenPipeError, ConnectionResetError):
                pass
        except TimeoutError as te:
            self.log_message("AGY timeout: model=%s reason=%s", agy_model, te)
            if proc is not None:
                kill_process_tree(proc)
            if stream:
                try:
                    self.send_sse_event('error', {
                        "type": "error",
                        "error": {"type": "api_error", "message": str(te)}
                    })
                    self.end_chunks()
                except Exception:
                    pass
            else:
                try:
                    self.send_error_json(504, "timeout_error", str(te))
                except Exception:
                    pass
        except (BrokenPipeError, ConnectionResetError, socket.error):
            return
        finally:
            if proc is not None:
                kill_process_tree(proc)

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

    server = ThreadedHTTPServer(('127.0.0.1', args.port), ClagyHandler)
    # Claim the listener before publishing its PID; a losing parallel launcher
    # must not replace the live daemon's PID file.
    get_or_create_bridge_token()
    fd, tmp = tempfile.mkstemp(prefix=".bridge-pid-", dir=os.path.dirname(pid_file))
    with os.fdopen(fd, "w") as f:
        f.write(str(os.getpid()))
    os.replace(tmp, pid_file)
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

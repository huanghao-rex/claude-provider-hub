#!/usr/bin/env python3
"""
clagy bridge - Local Anthropic Messages API adapter for Google Antigravity CLI (agy).
Enables Claude Code CLI to run backed by your Google Antigravity (AGY) quota with zero account risk.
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
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

DEFAULT_PORT = 58488
DEFAULT_MODEL = "gemini-3.8-flash-high"
AGY_BIN = os.path.expanduser("~/.local/bin/agy")

# Map standard Claude models to AGY models
MODEL_MAP = {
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

def resolve_model(requested_model):
    if requested_model in MODEL_MAP:
        return MODEL_MAP[requested_model]
    if requested_model.startswith("gemini-") or requested_model.startswith("claude-"):
        return requested_model
    return DEFAULT_MODEL

def format_anthropic_to_prompt(system_prompt, messages, tools):
    parts = []
    
    if system_prompt:
        # If system is a list of blocks, extract text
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

    def do_GET(self):
        if self.path in ('/health', '/v1/health'):
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(json.dumps({"status": "clagy", "version": "1.0", "backend": "agy"}).encode())
            return
            
        if self.path.startswith('/v1/models'):
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Connection', 'close')
            self.end_headers()
            models_data = {
                "object": "list",
                "data": [
                    {"id": "gemini-3.8-flash-high", "object": "model", "created": int(time.time()), "owned_by": "google"},
                    {"id": "gemini-4-argon-high", "object": "model", "created": int(time.time()), "owned_by": "google"},
                    {"id": "claude-sonnet-4-6", "object": "model", "created": int(time.time()), "owned_by": "anthropic"}
                ]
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

        requested_model = req_data.get("model", DEFAULT_MODEL)
        target_model = resolve_model(requested_model)
        system_prompt = req_data.get("system", "")
        messages = req_data.get("messages", [])
        tools = req_data.get("tools", [])
        stream = req_data.get("stream", True)

        msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        prompt = format_anthropic_to_prompt(system_prompt, messages, tools)
        with open("/Users/huanghao/Developer/clagy/bridge_debug.log", "a") as dbg:
            dbg.write(f"\n=== NEW REQUEST {msg_id} ===\n")
            dbg.write(f"Model: {target_model}, Stream: {stream}\n")
            dbg.write(f"Prompt ({len(prompt)} chars):\n{prompt[:300]}...\n")
        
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

            # message_start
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

            # Read stream from agy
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
            stderr_out = proc.stderr.read()
            with open("/Users/huanghao/Developer/clagy/bridge_debug.log", "a") as dbg:
                dbg.write(f"agy returncode: {proc.returncode}\n")
                if stderr_out:
                    dbg.write(f"agy stderr: {stderr_out}\n")
                dbg.write(f"agy full_text ({len(full_text)} chars): {full_text}\n")
            
            # Now inspect full_text for tool_calls vs text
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
            # Non-streaming response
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
            stderr_out = proc.stderr.read()
            with open("/Users/huanghao/Developer/clagy/bridge_debug.log", "a") as dbg:
                dbg.write(f"agy returncode: {proc.returncode}\n")
                if stderr_out:
                    dbg.write(f"agy stderr: {stderr_out}\n")
                dbg.write(f"agy full_text ({len(full_text)} chars): {full_text}\n")
            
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
    parser = argparse.ArgumentParser(description="clagy bridge - Local Anthropic to Antigravity CLI Bridge")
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

    if args.daemon:
        # Fork daemon
        pid = os.fork()
        if pid > 0:
            print(f"Started clagy daemon on port {args.port} (PID {pid}).")
            with open(pid_file, "w") as f:
                f.write(str(pid))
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

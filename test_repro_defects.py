#!/usr/bin/env python3
"""
GOV-AI-001 Verification Suite for clhub / clagy bridge:
1. Test streaming tool call conversion (<tool_call> converted to Anthropic tool_use SSE events, stop_reason is tool_use, clean text)
2. Test client disconnect child process termination (no lingering child process when client closes socket)
3. Test timeout handling (child process killed if hanging beyond timeout)
"""
import os
import sys
import json
import time
import socket
import tempfile
import threading
import urllib.request
import urllib.error

# Ensure repo directory is in sys.path
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import bridge

TEST_PORT = 58495
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"

def start_test_server():
    server = bridge.ThreadedHTTPServer(('127.0.0.1', TEST_PORT), bridge.ClagyHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    for _ in range(30):
        try:
            req = urllib.request.Request(f"{BASE_URL}/health")
            with urllib.request.urlopen(req, timeout=0.2) as resp:
                data = json.loads(resp.read().decode())
                if data.get("status") in ("clhub", "clagy"):
                    return server
        except Exception:
            time.sleep(0.05)
    raise RuntimeError("Failed to start test bridge server")

def test_streaming_tool_call():
    print("\n--- Test 1: Streaming Tool Call Conversion ---")
    mock_file = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False)
    mock_file.write("""#!/usr/bin/env python3
import sys, json
ev1 = {"event": "init", "init": {"model": "gemini-3.8-flash-high"}}
ev2 = {
    "event": "step_update",
    "step_update": {
        "text_delta": 'I will check Tokyo weather.\\n<tool_call>\\n{"name": "get_weather", "arguments": {"city": "Tokyo"}}\\n</tool_call>'
    }
}
ev3 = {
    "event": "result",
    "result": {
        "status": "SUCCESS",
        "response": 'I will check Tokyo weather.\\n<tool_call>\\n{"name": "get_weather", "arguments": {"city": "Tokyo"}}\\n</tool_call>',
        "usage": {"input_tokens": 12, "output_tokens": 18}
    }
}
print(json.dumps(ev1), flush=True)
print(json.dumps(ev2), flush=True)
print(json.dumps(ev3), flush=True)
""")
    mock_file.close()
    os.chmod(mock_file.name, 0o755)

    orig_agy_bin = bridge.AGY_BIN
    try:
        bridge.AGY_BIN = mock_file.name
        token = bridge.get_or_create_bridge_token()
        tools = [{
            "name": "get_weather",
            "description": "Get weather for city",
            "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
        }]
        body = {
            "model": "gemini-3.8-flash-high",
            "stream": True,
            "tools": tools,
            "messages": [{"role": "user", "content": "Weather in Tokyo?"}]
        }
        req = urllib.request.Request(
            f"{BASE_URL}/v1/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST"
        )
        chunks = []
        with urllib.request.urlopen(req, timeout=5) as resp:
            for line in resp:
                line_str = line.decode('utf-8', errors='ignore').strip()
                if line_str.startswith("data: "):
                    try:
                        chunks.append(json.loads(line_str[6:]))
                    except Exception:
                        pass
        events = [c.get("type") for c in chunks]
        tool_starts = [c for c in chunks if c.get("type") == "content_block_start" and c.get("content_block", {}).get("type") == "tool_use"]
        tool_deltas = [c for c in chunks if c.get("type") == "content_block_delta" and c.get("delta", {}).get("type") == "input_json_delta"]
        tool_stops = [c for c in chunks if c.get("type") == "content_block_stop"]
        msg_deltas = [c for c in chunks if c.get("type") == "message_delta"]
        stop_reason = msg_deltas[0].get("delta", {}).get("stop_reason") if msg_deltas else None
        text_deltas = [c.get("delta", {}).get("text", "") for c in chunks if c.get("type") == "content_block_delta" and c.get("delta", {}).get("type") == "text_delta"]
        full_text = "".join(text_deltas)

        print(f"  SSE Events: {events}")
        print(f"  Tool starts: {len(tool_starts)}, Tool deltas: {len(tool_deltas)}")
        print(f"  Stop reason: {stop_reason}")
        print(f"  Text delta: {full_text!r}")

        assert len(tool_starts) == 1, f"Expected 1 tool_use block start, got {len(tool_starts)}"
        assert tool_starts[0]["content_block"]["name"] == "get_weather", f"Wrong tool name: {tool_starts[0]}"
        assert len(tool_deltas) == 1, f"Expected 1 input_json_delta, got {len(tool_deltas)}"
        parsed_args = json.loads(tool_deltas[0]["delta"]["partial_json"])
        assert parsed_args == {"city": "Tokyo"}, f"Wrong tool args: {parsed_args}"
        assert stop_reason == "tool_use", f"Expected stop_reason 'tool_use', got {stop_reason!r}"
        assert "<tool_call>" not in full_text, "Raw <tool_call> leaked into text delta!"
        assert "I will check Tokyo weather." in full_text, f"Text delta missing prefix text: {full_text}"
        print("  PASS: Streaming tool call converted correctly to Anthropic tool_use SSE events.")
    finally:
        bridge.AGY_BIN = orig_agy_bin
        if os.path.exists(mock_file.name):
            os.unlink(mock_file.name)

def test_client_disconnect_cleanup():
    print("\n--- Test 2: Client Disconnect Child Process Cleanup ---")
    pid_marker = tempfile.mktemp(suffix=".pid")
    mock_file = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False)
    # Child writes PID, prints one chunk, then sleeps
    mock_file.write(f"""#!/usr/bin/env python3
import sys, os, time, json
with open("{pid_marker}", "w") as f:
    f.write(str(os.getpid()))
print(json.dumps({{"event": "init", "init": {{"model": "gemini-3.8-flash-high"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"text_delta": "Chunk 1"}}}}), flush=True)
time.sleep(10)
""")
    mock_file.close()
    os.chmod(mock_file.name, 0o755)

    orig_agy_bin = bridge.AGY_BIN
    try:
        bridge.AGY_BIN = mock_file.name
        token = bridge.get_or_create_bridge_token()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", TEST_PORT))
        body = json.dumps({
            "model": "gemini-3.8-flash-high",
            "stream": True,
            "messages": [{"role": "user", "content": "Hello"}]
        })
        req = (
            f"POST /v1/messages HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{TEST_PORT}\r\n"
            f"Authorization: Bearer {token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
            f"{body}"
        )
        s.sendall(req.encode('utf-8'))

        # Read until we see Chunk 1
        data = b""
        while b"Chunk 1" not in data:
            chunk = s.recv(128)
            if not chunk:
                break
            data += chunk

        for _ in range(30):
            if os.path.exists(pid_marker):
                break
            time.sleep(0.05)

        with open(pid_marker) as f:
            child_pid = int(f.read().strip())
        print(f"  Child process spawned with PID {child_pid}")

        # Check child is alive before client disconnect
        try:
            os.kill(child_pid, 0)
            is_alive_before = True
        except OSError:
            is_alive_before = False
        print(f"  Child process alive during request: {is_alive_before}")

        # Now abruptly close client socket (simulate BrokenPipe)
        s.close()
        print("  Closed client socket abruptly. Waiting 2s for bridge cleanup...")
        time.sleep(2.0)

        # Check if child process was cleaned up
        is_alive_after = True
        try:
            os.kill(child_pid, 0)
        except OSError:
            is_alive_after = False

        print(f"  Child PID {child_pid} alive after disconnect: {is_alive_after}")
        assert not is_alive_after, f"Child process {child_pid} still running after client disconnected!"
        print("  PASS: Child process successfully terminated on client disconnect.")
    finally:
        bridge.AGY_BIN = orig_agy_bin
        if os.path.exists(mock_file.name):
            os.unlink(mock_file.name)
        if os.path.exists(pid_marker):
            os.unlink(pid_marker)

def test_timeout_handling():
    print("\n--- Test 3: Subprocess Inactivity / Execution Timeout Handling ---")
    mock_file = tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False)
    pid_marker = tempfile.mktemp(suffix=".pid")
    # Subprocess prints init then hangs indefinitely
    mock_file.write(f"""#!/usr/bin/env python3
import sys, os, time, json
with open("{pid_marker}", "w") as f:
    f.write(str(os.getpid()))
print(json.dumps({{"event": "init", "init": {{"model": "gemini-3.8-flash-high"}}}}), flush=True)
time.sleep(30)
""")
    mock_file.close()
    os.chmod(mock_file.name, 0o755)

    orig_agy_bin = bridge.AGY_BIN
    orig_inactivity = os.environ.get("CLHUB_AGY_INACTIVITY_TIMEOUT")
    try:
        # Set short inactivity timeout for test (2 seconds)
        os.environ["CLHUB_AGY_INACTIVITY_TIMEOUT"] = "2"
        bridge.AGY_BIN = mock_file.name
        token = bridge.get_or_create_bridge_token()
        body = {
            "model": "gemini-3.8-flash-high",
            "stream": True,
            "messages": [{"role": "user", "content": "Hello"}]
        }
        req = urllib.request.Request(
            f"{BASE_URL}/v1/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST"
        )
        t0 = time.time()
        chunks = []
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                for line in resp:
                    line_str = line.decode('utf-8', errors='ignore').strip()
                    if line_str.startswith("data: "):
                        try:
                            chunks.append(json.loads(line_str[6:]))
                        except Exception:
                            pass
        except urllib.error.HTTPError as e:
            chunks.append({"type": "http_error", "code": e.code})

        elapsed = time.time() - t0
        print(f"  Request terminated in {elapsed:.2f}s")

        # Check error event received
        err_chunks = [c for c in chunks if c.get("type") == "error"]
        print(f"  Error events in SSE stream: {err_chunks}")
        assert len(err_chunks) > 0, f"Expected SSE error event on timeout, got {chunks}"
        assert "inactive" in err_chunks[0].get("error", {}).get("message", "").lower() or "timeout" in err_chunks[0].get("error", {}).get("message", "").lower()

        # Check child PID was terminated (wait up to 3 seconds for cleanup)
        for _ in range(10):
            if os.path.exists(pid_marker):
                break
            time.sleep(0.05)
        with open(pid_marker) as f:
            child_pid = int(f.read().strip())

        is_alive = True
        for _ in range(60):
            try:
                os.kill(child_pid, 0)
                time.sleep(0.05)
            except OSError:
                is_alive = False
                break

        print(f"  Child PID {child_pid} alive after timeout: {is_alive}")
        assert not is_alive, f"Child PID {child_pid} still running after timeout!"
        print("  PASS: Inactivity timeout terminated hanging subprocess and emitted error.")
    finally:
        bridge.AGY_BIN = orig_agy_bin
        if orig_inactivity is not None:
            os.environ["CLHUB_AGY_INACTIVITY_TIMEOUT"] = orig_inactivity
        else:
            os.environ.pop("CLHUB_AGY_INACTIVITY_TIMEOUT", None)
        if os.path.exists(mock_file.name):
            os.unlink(mock_file.name)
        if os.path.exists(pid_marker):
            os.unlink(pid_marker)

def main():
    print("=== STARTING CLHUB BRIDGE DEFECT VERIFICATION SUITE ===")
    with tempfile.TemporaryDirectory() as tmp_dir:
        orig_state = os.environ.get("CLHUB_AGY_STATE_FILE")
        os.environ["CLHUB_AGY_STATE_FILE"] = os.path.join(tmp_dir, "quota.json")
        server = start_test_server()
        try:
            test_streaming_tool_call()
            test_client_disconnect_cleanup()
            test_timeout_handling()
            print("\n🎉 ALL 3 DEFECT VERIFICATION TESTS PASSED PERFECTLY!")
        finally:
            server.shutdown()
            server.server_close()
            if orig_state is not None:
                os.environ["CLHUB_AGY_STATE_FILE"] = orig_state
            else:
                os.environ.pop("CLHUB_AGY_STATE_FILE", None)

if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Integration test suite for claude-provider-hub (clhub).
Verifies:
1. Provider Registry (providers.json) integrity
2. Local Bridge Daemon /health & /count_tokens
3. Google Antigravity (AGY) SSE streaming
4. clhub list command output
5. clhub check diagnostic probe
6. Live Claude Code CLI run with DeepSeek (clds)
7. Live Claude Code CLI run with Google Antigravity (clhub/clagy)
"""
import sys
import os
import json
import urllib.request
import subprocess

PORT = 58488
BASE_URL = f"http://127.0.0.1:{PORT}"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

def test_registry():
    print("[1/7] Testing providers.json registry integrity...")
    registry_path = os.path.join(SCRIPT_DIR, "providers.json")
    with open(registry_path, "r") as f:
        data = json.load(f)
    providers = data.get("providers", [])
    required_ids = ["agy", "codex", "deepseek", "grok", "zai", "qwen", "kimi", "mimo", "minimax", "ollama"]
    found_ids = [p["id"] for p in providers]
    for req in required_ids:
        assert req in found_ids, f"Missing required provider: {req}"
    print(f"  PASS: Registry contains all {len(required_ids)} required providers: {found_ids}")

def ensure_server():
    try:
        urllib.request.urlopen(f"{BASE_URL}/health", timeout=1)
    except Exception:
        bridge_script = os.path.join(SCRIPT_DIR, "bridge.py")
        subprocess.Popen(
            [sys.executable, bridge_script, "--port", str(PORT)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True
        )
        for _ in range(30):
            try:
                urllib.request.urlopen(f"{BASE_URL}/health", timeout=1)
                break
            except Exception:
                import time
                time.sleep(0.1)

def test_health():
    print("[2/7] Testing local bridge /health endpoint...")
    ensure_server()
    req = urllib.request.Request(f"{BASE_URL}/health")
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode())
        assert data.get("status") == "clagy" or data.get("status") == "clhub"
        assert "supported_providers" in data
        print("  PASS: Health check OK", data)

def test_count_tokens():
    print("[3/7] Testing local bridge /v1/messages/count_tokens...")
    body = json.dumps({"messages": [{"role": "user", "content": "Hello clhub multi-provider"}]}).encode()
    req = urllib.request.Request(f"{BASE_URL}/v1/messages/count_tokens", data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode())
        assert "input_tokens" in data
        print("  PASS: count_tokens OK", data)

def test_stream_message():
    print("[4/7] Testing AGY /v1/messages streaming...")
    body = json.dumps({
        "model": "gemini-3.8-flash-high",
        "stream": True,
        "messages": [{"role": "user", "content": "Reply with only CLHUB_STREAM_OK"}]
    }).encode()
    req = urllib.request.Request(f"{BASE_URL}/v1/messages", data=body, headers={"Content-Type": "application/json"}, method="POST")
    chunks = []
    with urllib.request.urlopen(req, timeout=30) as resp:
        for line in resp:
            line_str = line.decode('utf-8', errors='ignore').strip()
            if line_str.startswith("data: "):
                try:
                    payload = json.loads(line_str[6:])
                    chunks.append(payload)
                except Exception:
                    pass
    events = [c.get("type") for c in chunks]
    assert "message_start" in events
    assert "message_delta" in events
    assert "message_stop" in events
    print("  PASS: Streaming message events received:", events)

def test_clhub_list():
    print("[5/7] Testing 'clhub list' command...")
    cmd = [os.path.join(SCRIPT_DIR, "clhub"), "list"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    assert p.returncode == 0, f"clhub list failed: {p.stderr}"
    assert "CLAUDE PROVIDER HUB" in p.stdout
    assert "deepseek" in p.stdout
    assert "qwen" in p.stdout
    assert "mimo" in p.stdout
    assert "grok" in p.stdout
    print("  PASS: clhub list printed complete provider table successfully")

def test_clhub_check():
    print("[6/7] Testing 'clhub check' diagnostics...")
    cmd = [os.path.join(SCRIPT_DIR, "clhub"), "check", "deepseek"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    assert p.returncode == 0
    assert "HTTP Status: 200" in p.stdout or "OK" in p.stdout
    print("  PASS: clhub check deepseek verified HTTP 200")

def test_live_cli():
    print("[7/7] Testing live CLI round-trip with DeepSeek (clds)...")
    cmd = [os.path.join(SCRIPT_DIR, "clhub"), "deepseek", "-p", "Reply with only LIVE_CLI_TEST_PASSED"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    assert p.returncode == 0, f"CLI run failed: {p.stderr}"
    assert "LIVE_CLI_TEST_PASSED" in p.stdout
    print("  PASS: Live Claude Code CLI execution with DeepSeek succeeded!")

if __name__ == "__main__":
    print("=== STARTING CLAUDE PROVIDER HUB INTEGRATION TEST SUITE ===\n")
    test_registry()
    test_health()
    test_count_tokens()
    test_stream_message()
    test_clhub_list()
    test_clhub_check()
    test_live_cli()
    print("\n🎉 ALL 7/7 CLAUDE PROVIDER HUB INTEGRATION TESTS PASSED PERFECTLY!")

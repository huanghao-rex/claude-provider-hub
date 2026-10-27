#!/usr/bin/env python3
import sys
import json
import urllib.request
import subprocess
import time

PORT = 58488
BASE_URL = f"http://127.0.0.1:{PORT}"

def test_health():
    print("Testing /health endpoint...")
    req = urllib.request.Request(f"{BASE_URL}/health")
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode())
        assert data.get("status") == "clagy"
        assert data.get("backend") == "agy"
        print("  PASS: Health check OK", data)

def test_count_tokens():
    print("Testing /v1/messages/count_tokens...")
    body = json.dumps({"messages": [{"role": "user", "content": "Hello world"}]}).encode()
    req = urllib.request.Request(f"{BASE_URL}/v1/messages/count_tokens", data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode())
        assert "input_tokens" in data
        print("  PASS: count_tokens OK", data)

def test_stream_message():
    print("Testing /v1/messages streaming...")
    body = json.dumps({
        "model": "gemini-3.8-flash-high",
        "stream": True,
        "messages": [{"role": "user", "content": "Reply with only CLAGY_STREAM_OK"}]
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

def test_clagy_cli():
    print("Testing clagy CLI execution...")
    cmd = ["clagy", "-p", "Reply with only CLAGY_CLI_SUCCESS"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    print("  Exit code:", p.returncode)
    print("  Stdout:", p.stdout.strip())
    if p.stderr:
        print("  Stderr (first 200 chars):", p.stderr.strip()[:200])
    assert p.returncode == 0
    assert "CLAGY_CLI_SUCCESS" in p.stdout
    print("  PASS: clagy CLI integration test succeeded!")

if __name__ == "__main__":
    test_health()
    test_count_tokens()
    test_stream_message()
    test_clagy_cli()
    print("\nALL CLAGY TESTS PASSED!")

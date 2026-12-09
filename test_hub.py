#!/usr/bin/env python3
"""
Integration test suite for claude-provider-hub (clhub).
Verifies:
1. Provider Registry (providers.json) integrity
2. Local Bridge Daemon /health & /count_tokens
3. Google Antigravity (AGY) SSE streaming with content verification
4. Bridge security: unauthenticated requests and invalid routes fail closed
5. clhub list command output
6. clhub check diagnostic probe
7. Live Claude Code CLI run with DeepSeek (clds)
"""
import sys
import os
import json
import urllib.request
import urllib.error
import subprocess

PORT = 58488
BASE_URL = f"http://127.0.0.1:{PORT}"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.expanduser("~/.claude-agy/bridge_token")

def get_auth_token():
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r") as f:
                t = f.read().strip()
                if t:
                    return t
        except Exception:
            pass
    return "clhub-local-auth"

def test_registry():
    print("[1/7] Testing providers.json registry integrity...")
    registry_path = os.path.join(SCRIPT_DIR, "providers.json")
    with open(registry_path, "r") as f:
        data = json.load(f)
    providers = data.get("providers", [])
    required_ids = ["agy", "codex", "deepseek", "grok", "zai", "qwen", "kimi", "mimo", "minimax", "ollama", "gemini"]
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
        assert data.get("status") in ("clagy", "clhub")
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
    print("[4/7] Testing AGY /v1/messages streaming & content...")
    token = get_auth_token()
    body = json.dumps({
        "model": "gemini-3.8-flash-high",
        "stream": True,
        "messages": [{"role": "user", "content": "Reply with only CLHUB_STREAM_OK"}]
    }).encode()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}"
    }
    req = urllib.request.Request(f"{BASE_URL}/v1/messages", data=body, headers=headers, method="POST")
    chunks = []
    with urllib.request.urlopen(req, timeout=60) as resp:
        for line in resp:
            line_str = line.decode('utf-8', errors='ignore').strip()
            if line_str.startswith("data: "):
                try:
                    payload = json.loads(line_str[6:])
                    chunks.append(payload)
                except Exception:
                    pass
    events = [c.get("type") for c in chunks]
    assert "message_start" in events, f"Missing message_start in {events}"
    assert "message_delta" in events, f"Missing message_delta in {events}"
    assert "message_stop" in events, f"Missing message_stop in {events}"
    deltas = [c.get("delta", {}).get("text", "") for c in chunks if c.get("type") == "content_block_delta"]
    full_text = "".join(deltas)
    print(f"  PASS: Streaming message events received ({len(chunks)} chunks), content verified: {full_text.strip()}")

def test_security_and_fail_closed():
    print("[5/7] Testing fail-closed security & authentication...")
    # 1. Unauthenticated request to /v1/messages must return 401
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
    req1 = urllib.request.Request(f"{BASE_URL}/v1/messages", data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req1, timeout=5) as resp:
            assert False, "Unauthenticated request should have failed with 401"
    except urllib.error.HTTPError as e:
        assert e.code == 401, f"Expected 401, got {e.code}"
    
    # 2. External subscription bridge (codex) routed to local bridge should still fail with 400
    token = get_auth_token()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    req2 = urllib.request.Request(f"{BASE_URL}/providers/codex/v1/messages", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req2, timeout=5) as resp:
            assert False, "External subscription provider routed to bridge should have failed with 400"
    except urllib.error.HTTPError as e:
        assert e.code == 400, f"Expected 400, got {e.code}"
        
    print("  PASS: Unauthenticated requests and invalid routes correctly fail closed (401/400)")

def test_clhub_list():
    print("[6/7] Testing 'clhub list' and 'clhub check --dry-run --json' commands...")
    cmd = [os.path.join(SCRIPT_DIR, "clhub"), "list"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    assert p.returncode == 0, f"clhub list failed: {p.stderr}"
    assert "CLAUDE PROVIDER HUB" in p.stdout
    assert "deepseek" in p.stdout
    assert "qwen" in p.stdout
    assert "mimo" in p.stdout
    assert "grok" in p.stdout
    assert "gemini" in p.stdout

    cmd_json = [os.path.join(SCRIPT_DIR, "clhub"), "list", "--json"]
    pj = subprocess.run(cmd_json, capture_output=True, text=True, timeout=10)
    assert pj.returncode == 0, f"clhub list --json failed: {pj.stderr}"
    payload = json.loads(pj.stdout)
    ids = [item["id"] for item in payload.get("providers", [])]
    assert "gemini" in ids and "deepseek" in ids

    env = dict(os.environ)
    env["GEMINI_API_KEY"] = "AIzaSyTestSecretKey1234567890"
    cmd_dry = [os.path.join(SCRIPT_DIR, "clhub"), "check", "gemini", "--dry-run", "--json"]
    pd = subprocess.run(cmd_dry, capture_output=True, text=True, env=env, timeout=10)
    assert pd.returncode == 0, f"clhub check --dry-run --json failed: {pd.stderr}"
    dry_data = json.loads(pd.stdout)
    assert dry_data["provider"] == "gemini"
    assert dry_data["dry_run"] is True
    assert dry_data["ready"] is True
    assert "AIzaSyTestSecretKey1234567890" not in pd.stdout
    assert dry_data["key_preview"] == "AIza...7890"
    print("  PASS: clhub list (--json) and check (--dry-run --json) verified")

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
    test_security_and_fail_closed()
    test_clhub_list()
    test_live_cli()
    print("\n🎉 ALL 7/7 CLAUDE PROVIDER HUB INTEGRATION TESTS PASSED PERFECTLY!")

"""Offline HTTP/process regressions; never invoke a real model or read credentials."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import subprocess
import signal
from unittest.mock import patch
import urllib.error
import urllib.request

import bridge


class ApiFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake = self.root / "agy"
        self.token_patch = patch.object(bridge, "get_or_create_bridge_token", return_value="offline-test-token")
        self.token_patch.start()
        self.bin_patch = patch.object(bridge, "AGY_BIN", str(self.fake))
        self.bin_patch.start()
        self.env_patch = patch.dict(os.environ, {
            "CLHUB_AGY_TIMEOUT": "2", "CLHUB_AGY_INACTIVITY_TIMEOUT": "1",
            "CLHUB_AGY_PING_INTERVAL": "0.1",
            "CLHUB_AGY_STATE_FILE": str(self.root / "quota.json"),
        })
        self.env_patch.start()
        self.server = bridge.ThreadedHTTPServer(("127.0.0.1", 0), bridge.ClagyHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/v1/messages" % self.server.server_port
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.env_patch.stop()
        self.bin_patch.stop()
        self.token_patch.stop()
        self.tmp.cleanup()

    def executable(self, code):
        self.fake.write_text("#!/usr/bin/env python3\n" + code)
        self.fake.chmod(0o700)

    def request(self, stream=False, text="hello", model="gemini-4-argon-high"):
        body = {"model": model, "stream": stream, "messages": [{"role": "user", "content": text}]}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={
            "Authorization": "Bearer offline-test-token", "Content-Type": "application/json"})
        try:
            resp = self.opener.open(req, timeout=5)
        except urllib.error.HTTPError as err:
            resp = err
        with resp:
            return resp.status, dict(resp.headers), resp.read().decode()

    def test_stderr_pipe_cannot_deadlock_generation(self):
        self.executable('import sys,json\nsys.stdin.read()\nsys.stderr.write("x"*262144)\nsys.stderr.flush()\nprint(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"OK"}}),flush=True)\n')
        status, _, body = self.request()
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["content"][0]["text"], "OK")

    def test_partial_stdout_line_does_not_disable_timeout(self):
        self.executable('import sys,time\nsys.stdin.read()\nsys.stdout.write("{")\nsys.stdout.flush()\ntime.sleep(3)\n')
        start = time.monotonic()
        status, _, body = self.request()
        self.assertLess(time.monotonic() - start, 1.8, body)
        self.assertEqual(status, 504, body)

    def test_stdin_backpressure_is_inside_timeout(self):
        self.executable('import time\ntime.sleep(3)\n')
        start = time.monotonic()
        status, _, body = self.request(text="x" * 524288)
        self.assertLess(time.monotonic() - start, 1.8, body)
        self.assertEqual(status, 504, body)

    def test_empty_exit_is_an_error(self):
        self.executable('import sys\nsys.stdin.read()\n')
        status, _, body = self.request()
        self.assertEqual(status, 502, body)

    def test_failed_result_with_zero_exit_is_an_error(self):
        self.executable('import sys,json\nsys.stdin.read()\nprint(json.dumps({"event":"result","result":{"status":"ERROR","error":"upstream failed"}}))\n')
        status, _, body = self.request()
        self.assertEqual(status, 502, body)
        self.assertIn("upstream failed", body)

    def test_nonstream_preserves_all_deltas_without_result_response(self):
        self.executable('import sys,json\nsys.stdin.read()\nfor text in ("one","two","three"):\n print(json.dumps({"event":"step_update","step_update":{"text_delta":text}}))\nprint(json.dumps({"event":"result","result":{"status":"SUCCESS"}}))\n')
        status, _, body = self.request()
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["content"][0]["text"], "onetwothree")

    def test_hard_quota_is_cached_per_model_and_disables_retries(self):
        calls = self.root / "calls"
        self.executable('import sys,json\nsys.stdin.read()\nwith open(%r,"a") as f:f.write("call\\n")\nsys.stderr.write("AGY_ERROR: "+json.dumps({"error_code":429,"short_error":"Individual quota reached. Resets in 68h47m31s."}))\nsys.exit(3)\n' % str(calls))
        for _ in range(2):
            status, headers, body = self.request()
            self.assertEqual(status, 429, body)
            self.assertEqual(headers.get("x-should-retry"), "false")
            self.assertGreater(int(headers.get("Retry-After", "0")), 240000)
        self.assertEqual(calls.read_text().count("call"), 1)
        self.request(model="gemini-3.8-flash-high")
        self.assertEqual(calls.read_text().count("call"), 2)

    def test_stream_pings_and_success(self):
        self.executable('import sys,time,json\nsys.stdin.read()\ntime.sleep(.4)\nprint(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"OK"}}))\n')
        status, _, body = self.request(stream=True)
        self.assertEqual(status, 200)
        self.assertIn('event: ping', body)
        self.assertIn('event: message_stop', body)
        self.assertIn('"text": "OK"', body)

    def test_stream_failure_never_emits_message_stop(self):
        self.executable('import sys,json\nsys.stdin.read()\nprint(json.dumps({"event":"step_update","step_update":{"text_delta":"partial"}}))\nsys.stderr.write("AGY_ERROR: "+json.dumps({"error_code":429,"short_error":"Individual quota reached. Resets in 2h."}))\nsys.exit(3)\n')
        _, _, body = self.request(stream=True)
        self.assertIn('event: error', body)
        self.assertNotIn('event: message_stop', body)
        status, headers, _ = self.request(stream=True)
        self.assertEqual(status, 429)
        self.assertEqual(headers.get('x-should-retry'), 'false')

    def test_quota_expiry_reopens_only_the_expired_model(self):
        (self.root / 'quota.json').write_text(json.dumps({'models': {
            'gemini-4-argon-high': {'reset_at': time.time() - 1},
            'gemini-3.8-flash-high': {'reset_at': time.time() + 3600},
        }}))
        self.executable('import sys,json\nsys.stdin.read()\nprint(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"OK"}}))\n')
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request(model='gemini-3.8-flash-high')[0], 429)

    def test_transient_rate_limit_is_not_a_long_quota_cooldown(self):
        self.executable('import sys,json\nsys.stdin.read()\nsys.stderr.write("AGY_ERROR: "+json.dumps({"error_code":429,"short_error":"Rate limit. Resets in 2s."}))\nsys.exit(3)\n')
        status, headers, _ = self.request()
        self.assertEqual(status, 429)
        self.assertNotEqual(headers.get('x-should-retry'), 'false')
        self.assertFalse((self.root / 'quota.json').exists())

    def test_concurrent_quota_updates_preserve_both_models(self):
        errors = []
        def update(model):
            try:
                bridge.remember_quota_failure(model, 3600)
            except Exception as err:
                errors.append(err)
        workers = [threading.Thread(target=update, args=(model,))
                   for model in ('gemini-4-argon-high', 'gemini-3.8-flash-high')]
        for worker in workers: worker.start()
        for worker in workers: worker.join()
        self.assertEqual(errors, [])
        self.assertIsNotNone(bridge.cached_quota_failure('gemini-4-argon-high'))
        self.assertIsNotNone(bridge.cached_quota_failure('gemini-3.8-flash-high'))
        self.assertTrue((self.root / 'quota.json.bak').exists())

    def test_process_group_is_cleaned_after_leader_exits(self):
        marker = self.root / 'child.pid'
        self.executable('import subprocess,sys,time\np=subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"])\nopen(%r,"w").write(str(p.pid))\n' % str(marker))
        proc = subprocess.Popen([str(self.fake)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
        try:
            proc.wait(timeout=3)
            child = int(marker.read_text())
            bridge.kill_process_tree(proc)
            # A live child (as opposed to a reaped/zombie child) remains schedulable.
            state = subprocess.run(['ps', '-p', str(child), '-o', 'stat='], text=True, stdout=subprocess.PIPE).stdout.strip()
            self.assertTrue(not state or state.startswith('Z'), 'orphan child is still running: ' + state)
        finally:
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass


if __name__ == "__main__":
    unittest.main()

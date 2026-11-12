"""Installed Claude CLI against a fake local AGY, with no cloud model requests."""
import json
import os
from pathlib import Path
import subprocess
import time
import unittest

import bridge
from test_api_failures import ApiFailures


class CliTransport(ApiFailures):
    # Reuse only the isolated fixture, not the parent's test cases.
    def run_cli(self):
        config = self.root / 'claude'
        config.mkdir(exist_ok=True)
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(config),
                   ANTHROPIC_BASE_URL=self.url.removesuffix('/v1/messages'),
                   ANTHROPIC_API_KEY='offline-test-token', ANTHROPIC_AUTH_TOKEN='offline-test-token',
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', DISABLE_PROMPT_CACHING='1')
        for key in ('CLAUDECODE', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_USE_BEDROCK',
                    'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'):
            env.pop(key, None)
        return subprocess.run([
            'claude', '--bare', '--setting-sources', '', '--settings', '{"disableAllHooks":true}',
            '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
            '--no-session-persistence', '--system-prompt', 'Reply with OK only.',
            '--model', 'gemini-4-argon-high', '--output-format', 'json', '-p', 'Reply with OK only.',
        ], env=env, cwd=self.root, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)

    def test_installed_cli_stops_retrying_cached_hard_quota(self):
        bridge.remember_quota_failure('gemini-4-argon-high', 7200)
        self.executable('raise RuntimeError("cached request must not invoke AGY")\n')
        start = time.monotonic()
        result = self.run_cli()
        self.assertLess(time.monotonic() - start, 8, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload['is_error'], result.stdout)
        self.assertIn('quota exhausted', payload['result'])

    def test_installed_cli_accepts_successful_sse(self):
        self.executable('import sys,json\nsys.stdin.read()\nprint(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"OK"}}))\n')
        result = self.run_cli()
        payload = json.loads(result.stdout)
        self.assertFalse(payload['is_error'], result.stdout + result.stderr)
        self.assertEqual(payload['result'], 'OK')

    def test_installed_cli_first_quota_failure_calls_upstream_once(self):
        calls = self.root / 'calls'
        self.executable('import sys,json\nsys.stdin.read()\nwith open(%r,"a") as f:f.write("call\\n")\nsys.stderr.write("AGY_ERROR: "+json.dumps({"error_code":429,"short_error":"Individual quota reached. Resets in 2h."}))\nsys.exit(3)\n' % str(calls))
        start = time.monotonic()
        result = self.run_cli()
        self.assertLess(time.monotonic() - start, 8, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload['is_error'], result.stdout + result.stderr)
        self.assertEqual(calls.read_text(), 'call\n')


# ApiFailures is a reusable fixture here; run only the CLI-specific tests.
def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for name in ('test_installed_cli_stops_retrying_cached_hard_quota',
                 'test_installed_cli_accepts_successful_sse',
                 'test_installed_cli_first_quota_failure_calls_upstream_once'):
        suite.addTest(CliTransport(name))
    return suite


if __name__ == '__main__':
    unittest.main()

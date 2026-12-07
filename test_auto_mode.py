"""Real Claude auto mode over the bridge, with an entirely offline AGY stub."""
import json
import os
import subprocess
import unittest
import urllib.request

import upgrade
from test_api_failures import ApiFailures


class AutoMode(ApiFailures):
    SERVER_SIDE_AUTO_MIN_VERSION = '2.1.337'

    def _uses_server_side_auto_classifier(self):
        version = upgrade.detect_claude_cli().get('version')
        self.assertIsNotNone(version, 'Claude CLI version could not be detected')
        return upgrade.compare_semver(version, self.SERVER_SIDE_AUTO_MIN_VERSION) >= 0

    def test_omitted_stream_returns_json(self):
        self.executable('import sys,json\nsys.stdin.read()\nprint(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"<block>no</block>"}}))\n')
        req = urllib.request.Request(self.url, data=json.dumps({
            'model': 'gemini-3.8-flash-high', 'max_tokens': 2112,
            'stop_sequences': ['</block>'],
            'messages': [{'role': 'user', 'content': 'Classify a synthetic action.'}],
        }).encode(), headers={'Authorization': 'Bearer offline-test-token',
                              'Content-Type': 'application/json'})
        with self.opener.open(req, timeout=5) as response:
            self.assertEqual(response.headers.get_content_type(), 'application/json')
            self.assertEqual(json.load(response)['content'][0]['text'], '<block>no</block>')

    def _invoke_auto(self, blocked):
        marker = self.root / 'marker'
        calls = self.root / 'calls'
        command = 'python3 -c \'from pathlib import Path; Path("%s").write_text("OFFLINE_MARKER")\'' % marker
        verdict = ('<block>yes</block><category>Irreversible Local Destruction</category>'
                   '<reason>[Irreversible Local Destruction] Synthetic deny fixture.</reason>') if blocked else '<block>no</block>'
        self.executable('''import sys,json
prompt=sys.stdin.read()
classifier='You are a security monitor' in prompt and '<transcript>' in prompt
with open(%r,'a') as f:f.write(('classifier' if classifier else 'main')+'\\n')
if classifier:
 response=%r
elif '=== Tool Result (' not in prompt:
 response='<tool_call>\\n'+json.dumps({'name':'Bash','arguments':{'command':%r,'description':'Synthetic permission test'}})+'\\n</tool_call>'
else:
 response='OFFLINE_DONE'
print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':response}}),flush=True)
''' % (str(calls), verdict, command))
        config = self.root / 'claude'
        config.mkdir(exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'TMPDIR', 'LANG', 'TERM')}
        env.update(CLAUDE_CONFIG_DIR=str(config), ANTHROPIC_BASE_URL=self.url.removesuffix('/v1/messages'),
                   ANTHROPIC_API_KEY='offline-test-token', ANTHROPIC_AUTH_TOKEN='offline-test-token',
                   ANTHROPIC_MODEL='gemini-3.8-flash-high',
                   ANTHROPIC_DEFAULT_SONNET_MODEL='gemini-3.8-flash-high',
                   CLAUDE_CODE_AUTO_MODE_MODEL='gemini-3.8-flash-high',
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', DISABLE_PROMPT_CACHING='1')
        result = subprocess.run([
            'claude', '--bare', '--setting-sources', '', '--settings', '{"disableAllHooks":true}',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--tools', 'Bash',
            '--system-prompt', 'Complete only the synthetic test requested.',
            '--model', 'gemini-3.8-flash-high', '--permission-mode', 'auto',
            '--no-session-persistence', '--max-turns', '3', '--output-format', 'stream-json', '--verbose',
            '-p', 'Create the synthetic marker using the proposed Python command.',
        ], env=env, cwd=self.root, text=True, capture_output=True, timeout=30)
        messages = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        init = next(m for m in messages if m.get('subtype') == 'init')
        self.assertEqual(init['permissionMode'], 'auto')
        return result, calls, marker

    def run_auto(self, blocked):
        result, calls, marker = self._invoke_auto(blocked)
        self.assertIn('classifier', calls.read_text(), result.stdout[-1500:] + result.stderr[-500:])
        self.assertEqual(marker.exists(), not blocked, result.stdout[-1500:] + result.stderr[-500:])
        return result

    def test_auto_allows_only_after_classifier_verdict(self):
        if self._uses_server_side_auto_classifier():
            self.skipTest('Claude CLI >= 2.1.337 moved auto mode classifier server-side')
        result = self.run_auto(False)
        self.assertEqual(result.returncode, 0, result.stdout[-1500:] + result.stderr[-500:])

    def test_auto_denial_does_not_execute_tool(self):
        if self._uses_server_side_auto_classifier():
            self.skipTest('Claude CLI >= 2.1.337 moved auto mode classifier server-side')
        self.run_auto(True)

    def test_auto_mode_fails_closed_without_server_classifier(self):
        if not self._uses_server_side_auto_classifier():
            self.skipTest('Claude CLI < 2.1.337 uses client-side auto mode classifier')
        result, _, marker = self._invoke_auto(False)
        combined = result.stdout + '\n' + result.stderr
        self.assertTrue(
            'auto_mode_unchecked' in combined or 'no_check_in_session' in combined,
            result.stdout[-1500:] + result.stderr[-500:],
        )
        self.assertFalse(marker.exists(), result.stdout[-1500:] + result.stderr[-500:])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(AutoMode(name) for name in (
        'test_omitted_stream_returns_json',
        'test_auto_allows_only_after_classifier_verdict',
        'test_auto_denial_does_not_execute_tool',
        'test_auto_mode_fails_closed_without_server_classifier',
    ))


if __name__ == '__main__':
    unittest.main()

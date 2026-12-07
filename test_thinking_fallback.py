"""DeepSeek thinking/history compatibility; local HTTP only, no credentials/models."""
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock, patch

import bridge


class ThinkingFallback(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.received = []
        self.context_limit = None
        self.reply_with_tool = False
        owner = self

        class DeepSeek(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers['Content-Length']))
                payload = json.loads(raw)
                owner.received.append(payload)
                if owner.context_limit and len(raw) + payload.get('max_tokens', 0) > owner.context_limit:
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({'type': 'error', 'error': {
                        'type': 'invalid_request_error',
                        'message': f"This model's maximum context length is {owner.context_limit} tokens."
                    }}).encode())
                    return
                turns = []
                for message in payload.get('messages', []):
                    if message['role'] == 'assistant':
                        content = message['content']
                        blocks = content if isinstance(content, list) else [{'type': 'text', 'text': content}]
                        if turns and turns[-1] is not None:
                            turns[-1].extend(blocks)
                        else:
                            turns.append(list(blocks))
                    else:
                        turns.append(None)
                has_tools = payload.get('tools') or any(
                    b.get('type') == 'tool_use' for turn in turns if turn for b in turn)
                missing = any(turn and not any(
                    b.get('type') == 'thinking' and b.get('thinking') for b in turn
                ) for turn in turns)
                thinking = payload.get('thinking', {}).get('type') != 'disabled'
                if thinking and has_tools and missing:
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({'type': 'error', 'error': {
                        'type': 'invalid_request_error',
                        'message': 'The `content[].thinking` in the thinking mode must be passed back to the API.'
                    }}).encode())
                    return
                content = ([{'type': 'tool_use', 'id': 'toolu_next_' + str(len(owner.received)),
                             'name': 'Read', 'input': {'file_path': 'synthetic.txt'}}]
                           if owner.reply_with_tool else [{'type': 'text', 'text': 'FALLBACK_OK'}])
                if thinking:
                    content.insert(0, {'type': 'thinking', 'thinking': 'synthetic reasoning', 'signature': 'sig'})
                response = {'id': 'msg_test', 'type': 'message', 'role': 'assistant',
                            'model': payload['model'], 'content': content,
                            'stop_reason': 'tool_use' if owner.reply_with_tool else 'end_turn',
                            'usage': {'input_tokens': 5, 'output_tokens': 2}}
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream' if payload.get('stream') else 'application/json')
                self.end_headers()
                if payload.get('stream'):
                    events = [{'type': 'message_start', 'message': dict(response, content=[], stop_reason=None)}]
                    for index, block in enumerate(content):
                        kind = block['type']
                        start = dict(block)
                        if kind == 'tool_use':
                            start['input'] = {}
                            delta = {'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])}
                        else:
                            start[kind] = ''
                            delta = {'type': kind + '_delta', kind: block[kind]}
                        events.append({'type': 'content_block_start', 'index': index, 'content_block': start})
                        events.append({'type': 'content_block_delta', 'index': index, 'delta': delta})
                        if kind == 'thinking':
                            events.append({'type': 'content_block_delta', 'index': index,
                                           'delta': {'type': 'signature_delta', 'signature': block['signature']}})
                        events.append({'type': 'content_block_stop', 'index': index})
                    events.extend([
                        {'type': 'message_delta', 'delta': {'stop_reason': response['stop_reason'], 'stop_sequence': None},
                         'usage': {'output_tokens': 2}},
                        {'type': 'message_stop'}])
                    for event in events:
                        self.wfile.write(('event: ' + event['type'] + '\ndata: ' + json.dumps(event) + '\n\n').encode())
                else:
                    self.wfile.write(json.dumps(response).encode())

            def log_message(self, *args):
                pass

        self.upstream = HTTPServer(('127.0.0.1', 0), DeepSeek)
        self.start_server(self.upstream)
        self.provider = {'id': 'deepseek', 'name': 'Synthetic DeepSeek', 'protocol': 'anthropic',
                         'auth': 'api', 'base_url': 'http://127.0.0.1:%d' % self.upstream.server_port,
                         'default_model': 'deepseek-chat', 'models': ['deepseek-chat']}
        self.stack.enter_context(patch.object(bridge, 'get_or_create_bridge_token', return_value='test-token'))
        self.stack.enter_context(patch.object(bridge, 'get_provider_key', return_value='synthetic-key'))
        self.stack.enter_context(patch.object(bridge, 'get_provider', side_effect=lambda p: self.provider if p == 'deepseek' else None))
        tmp_dir = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(bridge, 'AGY_BIN', str(tmp_dir / 'nonexistent-agy')))
        self.stack.enter_context(patch.object(bridge, 'cached_quota_failure', return_value=bridge.AgyFailure(429, 'synthetic quota')))
        self.stack.enter_context(patch.dict(bridge.os.environ, {
            'CLHUB_FALLBACK_PROVIDER': 'deepseek',
            'CLHUB_AGY_USAGE_PROBE': '0',
            'CLHUB_AGY_STATE_FILE': str(tmp_dir / 'quota.json'),
            'CLHUB_AGY_USAGE_CACHE': str(tmp_dir / 'agy_usage_cache.json'),
            'CLHUB_AGY_ACCOUNTS_DIR': str(tmp_dir / 'no-accounts'),
            'CLHUB_AGY_PREFERRED_FILE': str(tmp_dir / 'no-pref'),
        }))
        self.server = bridge.ThreadedHTTPServer(('127.0.0.1', 0), bridge.ClagyHandler)
        self.start_server(self.server)
        self.url = 'http://127.0.0.1:%d/v1/messages' % self.server.server_port
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start_server(self, server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def stop():
            server.shutdown()
            server.server_close()
            thread.join()
        self.stack.callback(stop)

    def body(self):
        return {'model': 'gemini-3.8-flash-high', 'thinking': {'type': 'enabled', 'budget_tokens': 2048},
                'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}],
                'messages': [
                    {'role': 'assistant', 'content': [
                        {'type': 'tool_use', 'id': 'toolu_foreign', 'name': 'Read', 'input': {}}]},
                    {'role': 'user', 'content': [
                        {'type': 'tool_result', 'tool_use_id': 'toolu_foreign', 'content': 'synthetic result'}]}]}

    def request(self, body):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={
            'Authorization': 'Bearer test-token', 'Content-Type': 'application/json'})
        try:
            response = self.opener.open(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, dict(response.headers), response.read().decode()

    def test_foreign_tool_history_can_fall_back_with_thinking_enabled(self):
        body = self.body()
        status, headers, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(json.loads(response)['content'][0]['text'], 'FALLBACK_OK')
        self.assertEqual(self.received[0]['thinking'], {'type': 'disabled'})
        self.assertEqual(self.received[0]['messages'], body['messages'])
        self.assertEqual(self.received[0]['tools'], body['tools'])
        self.assertEqual(headers.get('x-clhub-thinking'), 'disabled-incomplete-history')

    def test_oversized_agy_history_fits_deepseek_after_trimming_old_tool_output(self):
        self.context_limit = 1048576
        body = self.body()
        body.update(system='Keep the user constraints', max_tokens=128000, stream=True)
        old_result = body['messages'][1]['content'][0]
        old_result['content'] = [{'type': 'text', 'text': '01234567' * 507894}]
        body['messages'].insert(0, {'role': 'user', 'content': 'Inspect the device in read-only mode'})
        recent = self.body()['messages']
        recent[0]['content'][0]['id'] = recent[1]['content'][0]['tool_use_id'] = 'toolu_latest'
        body['messages'].extend([
            {'role': 'user', 'content': 'Check the current state first'},
            *recent, {'role': 'user', 'content': 'Continue'}])

        status, headers, response = self.request(body)

        self.assertEqual(status, 200, response)
        self.assertIn('event: message_stop', response)
        self.assertEqual(len(self.received), 1)
        forwarded = self.received[0]
        self.assertEqual(forwarded['system'], body['system'])
        self.assertEqual(forwarded['tools'], body['tools'])
        self.assertEqual(forwarded['max_tokens'], 128000)
        self.assertEqual(forwarded['messages'][:2], body['messages'][:2])
        self.assertEqual(forwarded['messages'][3:], body['messages'][3:])
        compacted = forwarded['messages'][2]['content'][0]
        self.assertEqual(compacted['tool_use_id'], old_result['tool_use_id'])
        self.assertIn('omitted', compacted['content'])
        self.assertEqual(headers.get('x-clhub-context'), 'trimmed-old-tool-results')

    def test_oversized_old_tool_arguments_are_removed_with_their_result(self):
        self.context_limit = 1048576
        body = self.body()
        body.update(max_tokens=128000, system=[{'type': 'text', 'text': 'Read-only'}])
        old_call, old_result = body['messages']
        old_call['content'][0]['input'] = {'value': 'x' * 1_000_000}
        old_result['content'].append({'type': 'text', 'text': 'Keep my instruction'})
        recent = self.body()['messages']
        recent[0]['content'][0]['id'] = recent[1]['content'][0]['tool_use_id'] = 'toolu_current'
        recent[0]['content'].append({'type': 'tool_use', 'id': 'toolu_parallel', 'name': 'Read', 'input': {}})
        body['messages'].extend([
            *recent, {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'toolu_parallel', 'content': 'latest'}]}])

        status, headers, response = self.request(body)

        self.assertEqual(status, 200, response)
        self.assertEqual(headers.get('x-clhub-context'), 'trimmed-old-tool-exchanges')
        forwarded = self.received[0]
        self.assertEqual(forwarded['system'][:1], body['system'])
        self.assertIn('omitted', forwarded['system'][1]['text'])
        self.assertEqual(forwarded['messages'], [
            {'role': 'user', 'content': [old_result['content'][1]]}, *body['messages'][2:]])

    def test_oversized_current_tool_result_is_rejected_locally_without_truncation(self):
        self.context_limit = 1048576
        body = self.body()
        body['max_tokens'] = 128000
        body['messages'][-1]['content'][0]['content'] = 'x' * 1_000_000

        status, headers, response = self.request(body)

        self.assertEqual(status, 400, response)
        self.assertIn('short handoff', response)
        self.assertEqual(headers.get('x-should-retry'), 'false')
        self.assertEqual(self.received, [])

    def test_fallback_can_shorten_stale_assistant_text_after_tool_trimming(self):
        self.context_limit = 1048576
        body = self.body()
        body.update(max_tokens=128000, system='Keep all user constraints')
        old_call, old_result = body['messages']
        old_result['content'][0]['content'] = 'r' * 700_000
        recent_call, recent_result = self.body()['messages']
        recent_call['content'][0]['id'] = recent_result['content'][0]['tool_use_id'] = 'toolu_current'
        instructions = {'role': 'user', 'content': 'Inspect state before changing the URL.'}
        newest_reply = {'role': 'assistant', 'content': 'The last verified state was the default URL.'}
        latest = {'role': 'user', 'content': 'Continue.'}
        body['messages'] = [
            instructions, {'role': 'assistant', 'content': [{'type': 'text', 'text': 'x' * 1_000_000}]},
            old_call, old_result, newest_reply, recent_call, recent_result, latest,
        ]

        status, headers, response = self.request(body)

        self.assertEqual(status, 200, response)
        self.assertEqual(headers.get('x-clhub-context'), 'trimmed-old-assistant-text')
        self.assertIn('historical assistant replies', self.received[0]['system'])
        self.assertIn(body['system'], self.received[0]['system'])
        self.assertEqual(self.received[0]['tools'], body['tools'])
        self.assertEqual(self.received[0]['max_tokens'], 128000)
        self.assertEqual(self.received[0]['messages'],
                         [instructions, newest_reply, recent_call, recent_result, latest])

    def test_adaptive_and_default_thinking_with_foreign_history(self):
        for thinking in ({'type': 'adaptive'}, None):
            with self.subTest(thinking=thinking):
                body = self.body()
                if thinking is None:
                    body.pop('thinking')
                else:
                    body['thinking'] = thinking
                status, _, response = self.request(body)
                self.assertEqual(status, 200, response)
                self.assertEqual(self.received[-1]['thinking'], {'type': 'disabled'})

    def test_streaming_foreign_history(self):
        body = self.body()
        body['stream'] = True
        status, headers, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertIn('event: message_stop', response)
        self.assertIn('FALLBACK_OK', response)
        self.assertEqual(headers.get('x-clhub-thinking'), 'disabled-incomplete-history')

    def test_complete_thinking_history_is_preserved(self):
        body = self.body()
        block = {'type': 'thinking', 'thinking': 'original synthetic reasoning', 'signature': 'original-signature'}
        body['messages'][0]['content'].insert(0, block)
        status, headers, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['thinking'], body['thinking'])
        self.assertEqual(self.received[-1]['messages'], body['messages'])
        self.assertNotIn('x-clhub-thinking', headers)

    def test_consecutive_assistant_blocks_form_one_complete_turn(self):
        body = self.body()
        body['messages'].insert(0, {'role': 'assistant', 'content': [
            {'type': 'thinking', 'thinking': 'synthetic reasoning', 'signature': 'sig'}]})
        status, headers, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['thinking'], body['thinking'])
        self.assertNotIn('x-clhub-thinking', headers)

    def test_later_complete_turn_does_not_hide_earlier_missing_thinking(self):
        body = self.body()
        body['messages'].extend([
            {'role': 'assistant', 'content': [
                {'type': 'thinking', 'thinking': 'synthetic reasoning', 'signature': 'sig'},
                {'type': 'tool_use', 'id': 'toolu_native', 'name': 'Read', 'input': {}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_native', 'content': 'ok'}]}])
        status, _, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['messages'], body['messages'])
        self.assertEqual(self.received[-1]['thinking'], {'type': 'disabled'})

    def test_multiple_tool_rounds_preserve_ids_and_results(self):
        body = self.body()
        self.reply_with_tool = True
        for _ in range(3):
            status, _, response = self.request(body)
            self.assertEqual(status, 200, response)
            content = json.loads(response)['content']
            tool = next(b for b in content if b['type'] == 'tool_use')
            self.assertEqual(self.received[-1]['messages'], body['messages'])
            body['messages'].extend([
                {'role': 'assistant', 'content': content},
                {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tool['id'], 'content': 'ok'}]}])

    def test_explicit_disabled_thinking_is_unchanged(self):
        body = self.body()
        body['thinking'] = {'type': 'disabled'}
        status, headers, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertNotIn('x-clhub-thinking', headers)

    def test_first_turn_keeps_thinking_enabled(self):
        body = self.body()
        body['messages'] = [{'role': 'user', 'content': 'synthetic question'}]
        status, headers, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['thinking'], body['thinking'])
        self.assertNotIn('x-clhub-thinking', headers)

    def test_text_only_assistant_history_with_tools_also_needs_compatibility(self):
        body = self.body()
        body['messages'] = [{'role': 'assistant', 'content': 'earlier synthetic answer'},
                            {'role': 'user', 'content': 'continue'}]
        status, _, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['thinking'], {'type': 'disabled'})

    def test_tool_history_without_tool_declarations_also_needs_compatibility(self):
        body = self.body()
        body.pop('tools')
        status, _, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['thinking'], {'type': 'disabled'})

    def test_plain_chat_without_tools_keeps_thinking(self):
        body = self.body()
        body.pop('tools')
        body['messages'] = [{'role': 'assistant', 'content': 'earlier synthetic answer'},
                            {'role': 'user', 'content': 'continue'}]
        status, _, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['thinking'], body['thinking'])

    def test_other_providers_are_not_adjusted(self):
        self.assertFalse(bridge.deepseek_needs_non_thinking_history({'id': 'kimi'}, self.body()))

    def test_empty_thinking_is_not_treated_as_recovered_reasoning(self):
        body = self.body()
        body['messages'][0]['content'].insert(0, {'type': 'thinking', 'thinking': ''})
        status, _, response = self.request(body)
        self.assertEqual(status, 200, response)
        self.assertEqual(self.received[-1]['thinking'], {'type': 'disabled'})

    def test_proxy_does_not_mutate_original_request(self):
        body = self.body()
        original = copy.deepcopy(body)
        handler = bridge.ClagyHandler.__new__(bridge.ClagyHandler)
        handler.headers = {}
        handler.wfile = io.BytesIO()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.log_message = Mock()
        handler.handle_anthropic_proxy(self.provider, body)
        self.assertEqual(json.loads(handler.wfile.getvalue())['content'][0]['text'], 'FALLBACK_OK')
        self.assertEqual(body, original)

    def test_live_failure_and_timeout_use_same_compatibility(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'agy'
            with patch.object(bridge, 'cached_quota_failure', return_value=None), \
                 patch.object(bridge, 'ensure_agy_workspace', return_value=directory), \
                 patch.object(bridge, 'AGY_BIN', str(fake)), \
                 patch.dict(bridge.os.environ, {
                     'CLHUB_AGY_STATE_FILE': str(Path(directory) / 'quota.json'),
                     'CLHUB_AGY_TIMEOUT': '2', 'CLHUB_AGY_INACTIVITY_TIMEOUT': '1'}):
                for failure in ('quota', 'upstream', 'timeout'):
                    with self.subTest(failure=failure):
                        code = ('import time; time.sleep(5)' if failure == 'timeout' else
                                'import sys,json; sys.stdin.read(); sys.stderr.write("AGY_ERROR: "+json.dumps('
                                + repr({'error_code': 429 if failure == 'quota' else 502,
                                        'short_error': 'Synthetic failure. Resets in 2h.'})
                                + ')); sys.exit(3)')
                        fake.write_text('#!/usr/bin/env python3\n' + code + '\n')
                        fake.chmod(0o700)
                        status, _, response = self.request(self.body())
                        self.assertEqual(status, 200, response)
                        self.assertEqual(self.received[-1]['thinking'], {'type': 'disabled'})

    def test_installed_claude_continues_tool_call_after_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'synthetic.txt').write_text('SYNTHETIC_TOOL_RESULT')
            fake = root / 'agy'
            tool = {'name': 'Read', 'arguments': {'file_path': str(root / 'synthetic.txt')}}
            text = '<tool_call>\n' + json.dumps(tool) + '\n</tool_call>'
            event = {'event': 'result', 'result': {'status': 'SUCCESS', 'response': text}}
            fake.write_text('#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\nprint(' + repr(json.dumps(event)) + ')\n')
            fake.chmod(0o700)
            env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'TMPDIR', 'LANG', 'TERM')}
            env.update(CLAUDE_CONFIG_DIR=str(root / 'claude'), ANTHROPIC_BASE_URL=self.url.removesuffix('/v1/messages'),
                       ANTHROPIC_API_KEY='test-token', ANTHROPIC_AUTH_TOKEN='test-token',
                       ANTHROPIC_MODEL='gemini-3.8-flash-high', CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                       DISABLE_PROMPT_CACHING='1')
            calls = []
            def quota(model):
                calls.append(model)
                return None if len(calls) == 1 else bridge.AgyFailure(429, 'synthetic quota')
            with patch.object(bridge, 'cached_quota_failure', side_effect=quota), \
                 patch.object(bridge, 'ensure_agy_workspace', return_value=directory), \
                 patch.object(bridge, 'AGY_BIN', str(fake)):
                result = subprocess.run([
                    'claude', '--bare', '--setting-sources', '',
                    '--settings', '{"disableAllHooks":true,"alwaysThinkingEnabled":true}',
                    '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                    '--tools', 'Read', '--allowedTools', 'Read', '--no-session-persistence',
                    '--system-prompt', 'Read the synthetic file once, then return the final answer.',
                    '--model', 'gemini-3.8-flash-high', '--max-turns', '3', '--output-format', 'json',
                    '-p', 'Read synthetic.txt once, then finish.',
                ], env=env, cwd=directory, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout[-1500:] + result.stderr[-500:])
            self.assertFalse(json.loads(result.stdout)['is_error'], result.stdout[-1500:])
            self.assertEqual(json.loads(result.stdout)['result'], 'FALLBACK_OK')
            payload = self.received[-1]
            self.assertEqual(payload['thinking'], {'type': 'disabled'})
            results = [block for message in payload['messages'] if isinstance(message['content'], list)
                       for block in message['content'] if block.get('type') == 'tool_result']
            self.assertTrue(any('SYNTHETIC_TOOL_RESULT' in json.dumps(block) for block in results))


if __name__ == '__main__':
    unittest.main()

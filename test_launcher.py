"""Exercise the launcher's embedded helpers with temporary files and fake CLI."""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parent
SOURCE = (ROOT / 'clhub').read_text()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import bridge


def embedded(marker):
    return SOURCE.split(marker, 1)[1].split("\nEOF", 1)[0].split("\n", 1)[1]


class Launcher(unittest.TestCase):
    def test_bare_gets_explicit_local_api_auth(self):
        function = re.search(r'^run_claude\(\) \{.*?^\}', SOURCE, re.M | re.S).group()
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / 'claude'
            fake.write_text('#!/usr/bin/env python3\nimport os,json\nprint(json.dumps({"auth_matches":os.environ.get("ANTHROPIC_API_KEY")=="synthetic-local-token"}))\n')
            fake.chmod(0o700)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ['PATH'],
                       ANTHROPIC_AUTH_TOKEN='synthetic-local-token', CLHUB_SKIP_PERMISSIONS='0')
            env.pop('ANTHROPIC_API_KEY', None)
            result = subprocess.run(['bash', '-c', function + '\nrun_claude --bare'],
                                    env=env, text=True, stdout=subprocess.PIPE, check=True)
            self.assertTrue(json.loads(result.stdout)['auth_matches'])

    def test_profile_trust_writes_valid_json_and_keeps_backup(self):
        code = embedded('python3 - "$PROFILE" << \'EOF\'')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '.claude.json'
            before = '{"keep":"user-value","projects":{}}'
            path.write_text(before)
            result = subprocess.run([sys.executable, '-c', code, tmp], cwd=tmp, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(path.read_text())['keep'], 'user-value')
            self.assertEqual((Path(tmp) / '.claude.json.bak').read_text(), before)

    def test_settings_preserve_chosen_model_and_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'settings.json'
            path.write_text(json.dumps({'model':'gemini-4-argon-high','hooks':{'keep':[]}}))
            result = subprocess.run([sys.executable, str(ROOT / 'model_sync.py'), 'picker', tmp, 'agy'], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(path.read_text())
            self.assertEqual(data['model'], 'gemini-4-argon-high')
            self.assertEqual(data['hooks'], {'keep':[]})

    def test_daemon_validation_rejects_stale_code(self):
        code = embedded('python3 - "$BRIDGE_SCRIPT" "$BRIDGE_PORT" << \'EOF\'')
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'fingerprint':self.server.fingerprint}).encode())
            def log_message(self, *args): pass
        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            server.fingerprint = 'old-code'
            args = [sys.executable, '-c', code, str(ROOT/'bridge.py'), str(server.server_port)]
            result = subprocess.run(args, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'running bridge differs', result.stderr)
            server.fingerprint = bridge.BRIDGE_FINGERPRINT
            self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
            with tempfile.TemporaryDirectory() as tmp:
                root_copy = Path(tmp)
                (root_copy / 'bridge.py').write_bytes((ROOT / 'bridge.py').read_bytes())
                (root_copy / 'model_sync.py').write_bytes((ROOT / 'model_sync.py').read_bytes())
                pkg = root_copy / 'clhub_bridge'
                pkg.mkdir()
                for p in (ROOT / 'clhub_bridge').glob('*.py'):
                    (pkg / p.name).write_bytes(p.read_bytes())
                fp_before = bridge.compute_bridge_fingerprint(str(root_copy / 'bridge.py'))
                self.assertEqual(fp_before, bridge.BRIDGE_FINGERPRINT)
                (pkg / 'tool_args.py').write_text('# modified\n')
                fp_after = bridge.compute_bridge_fingerprint(str(root_copy / 'bridge.py'))
                self.assertNotEqual(fp_after, fp_before)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_validation_waits_for_busy_bridge_and_rejects_if_still_busy(self):
        code = embedded('python3 - "$BRIDGE_SCRIPT" "$BRIDGE_PORT" << \'EOF\'')
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({
                    'fingerprint': 'old-code',
                    'active_requests': self.server.active_requests,
                }).encode())
            def log_message(self, *args): pass
        server = HTTPServer(('127.0.0.1', 0), Handler)
        server.active_requests = 2
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = dict(os.environ, HOME=tmp, CLHUB_RESTART_WAIT_SECONDS='0.3')
                args = [sys.executable, '-c', code, str(ROOT/'bridge.py'), str(server.server_port)]
                result = subprocess.run(args, env=env, capture_output=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b'2 active request(s) in flight', result.stderr)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_ensure_bridge_auto_restarts_idle_stale_daemon(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / '.claude-agy'
            state_dir.mkdir(mode=0o700)
            pid_file = state_dir / f'bridge_{port}.pid'
            fake_server = Path(tmp) / 'fake_old_bridge.py'
            fake_server.write_text(
                'import json, os, signal, sys\n'
                'from http.server import BaseHTTPRequestHandler, HTTPServer\n'
                'port, pid_path = int(sys.argv[1]), sys.argv[2]\n'
                'class H(BaseHTTPRequestHandler):\n'
                '    def do_GET(self):\n'
                '        self.send_response(200)\n'
                '        self.end_headers()\n'
                '        self.wfile.write(json.dumps({"status":"clhub","fingerprint":"old-code","active_requests":0}).encode())\n'
                '    def log_message(self, *args): pass\n'
                'srv = HTTPServer(("127.0.0.1", port), H)\n'
                'with open(pid_path, "w") as f: f.write(str(os.getpid()))\n'
                'signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))\n'
                'try:\n'
                '    srv.serve_forever()\n'
                'except KeyboardInterrupt:\n'
                '    pass\n'
                'finally:\n'
                '    srv.server_close()\n'
            )
            old_proc = subprocess.Popen([sys.executable, str(fake_server), str(port), str(pid_file)])
            try:
                for _ in range(30):
                    if pid_file.exists():
                        break
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists())

                ensure_fn = re.search(r'^ensure_bridge\(\) \{.*?^\}', SOURCE, re.M | re.S).group()
                script = (
                    f'set -euo pipefail\n'
                    f'BRIDGE_SCRIPT={json.dumps(str(ROOT / "bridge.py"))}\n'
                    f'BRIDGE_PORT={port}\n'
                    f'{ensure_fn}\n'
                    f'ensure_bridge\n'
                )
                env = dict(os.environ, HOME=tmp)
                res = subprocess.run(['bash', '-c', script], env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn('restarting idle bridge daemon', res.stderr)

                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3) as resp:
                    health = json.loads(resp.read().decode())
                expected = bridge.BRIDGE_FINGERPRINT
                self.assertEqual(health['fingerprint'], expected)
                self.assertEqual(health['active_requests'], 0)
            finally:
                subprocess.run([sys.executable, str(ROOT / 'bridge.py'), '--stop', '--port', str(port)],
                               env=dict(os.environ, HOME=tmp), capture_output=True)
                if old_proc.poll() is None:
                    old_proc.terminate()
                    old_proc.wait(timeout=3)

    def test_validation_waits_for_draining_bridge_then_restarts(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / '.claude-agy'
            state_dir.mkdir(mode=0o700)
            pid_file = state_dir / f'bridge_{port}.pid'
            ready_file = Path(tmp) / 'ready'
            fake_server = Path(tmp) / 'draining_bridge.py'
            fake_server.write_text(
                'import json, os, signal, sys, threading, time\n'
                'from http.server import BaseHTTPRequestHandler, HTTPServer\n'
                'port, pid_path, ready_path = int(sys.argv[1]), sys.argv[2], sys.argv[3]\n'
                'state = {"active": 1}\n'
                'class H(BaseHTTPRequestHandler):\n'
                '    def do_GET(self):\n'
                '        self.send_response(200)\n'
                '        self.end_headers()\n'
                '        self.wfile.write(json.dumps({"status":"clhub","fingerprint":"old-code","active_requests":state["active"]}).encode())\n'
                '    def log_message(self, *args): pass\n'
                'srv = HTTPServer(("127.0.0.1", port), H)\n'
                'with open(pid_path, "w") as f: f.write(str(os.getpid()))\n'
                'open(ready_path, "w").close()\n'
                'threading.Timer(0.25, lambda: state.__setitem__("active", 0)).start()\n'
                'signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))\n'
                'try:\n'
                '    srv.serve_forever()\n'
                'except KeyboardInterrupt:\n'
                '    pass\n'
                'finally:\n'
                '    srv.server_close()\n'
            )
            proc = subprocess.Popen([sys.executable, str(fake_server), str(port), str(pid_file), str(ready_file)])
            try:
                for _ in range(40):
                    if ready_file.exists():
                        break
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists())

                code = embedded('python3 - "$BRIDGE_SCRIPT" "$BRIDGE_PORT" << \'EOF\'')
                env = dict(os.environ, HOME=tmp, CLHUB_RESTART_WAIT_SECONDS='2.0')
                res = subprocess.run([sys.executable, '-c', code, str(ROOT / 'bridge.py'), str(port)],
                                     env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertIn('restarting idle bridge daemon', res.stderr)
                self.assertIsNotNone(proc.wait(timeout=3))
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)

    def test_health_tracks_active_requests_during_inflight_post(self):
        entered = threading.Event()
        release = threading.Event()
        orig_handle_agy = bridge.ClagyHandler.handle_agy
        orig_token_file = bridge.TOKEN_FILE
        def slow_handle_agy(handler_self, req_data):
            entered.set()
            release.wait(timeout=5)
            handler_self.send_response(200)
            handler_self.send_header('Content-Type', 'application/json')
            handler_self.send_header('Connection', 'close')
            handler_self.end_headers()
            handler_self.wfile.write(b'{"id":"msg_test","type":"message","content":[]}')

        with tempfile.TemporaryDirectory() as tmp:
            bridge.TOKEN_FILE = str(Path(tmp) / 'bridge_token')
            server = bridge.ThreadedHTTPServer(('127.0.0.1', 0), bridge.ClagyHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            bridge.ClagyHandler.handle_agy = slow_handle_agy
            try:
                port = server.server_port
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3) as resp:
                    self.assertEqual(json.loads(resp.read().decode())['active_requests'], 0)

                token = bridge.get_or_create_bridge_token()
                post_err = []
                def do_post():
                    try:
                        req = urllib.request.Request(
                            f'http://127.0.0.1:{port}/v1/messages',
                            data=b'{"messages":[{"role":"user","content":"hi"}]}',
                            headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'},
                            method='POST',
                        )
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            resp.read()
                    except Exception as exc:
                        post_err.append(exc)

                worker = threading.Thread(target=do_post, daemon=True)
                worker.start()
                self.assertTrue(entered.wait(timeout=3))
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3) as resp:
                    self.assertEqual(json.loads(resp.read().decode())['active_requests'], 1)

                release.set()
                worker.join(timeout=5)
                self.assertEqual(post_err, [])
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3) as resp:
                    self.assertEqual(json.loads(resp.read().decode())['active_requests'], 0)
            finally:
                release.set()
                bridge.ClagyHandler.handle_agy = orig_handle_agy
                bridge.TOKEN_FILE = orig_token_file
                server.shutdown()
                server.server_close()
                thread.join()


class ProfileSyncTests(unittest.TestCase):
    def test_sync_profile_preserves_existing_settings_and_enables_selected_plugins(self):
        import profile_sync
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / '.claude'
            prof = Path(tmp) / '.claude-agy'
            (host / 'skills').mkdir(parents=True)
            (host / 'CLAUDE.md').write_text('# host')
            (host / 'plugins' / 'cache' / 'caveman').mkdir(parents=True)
            (host / 'plugins' / 'cache' / 'conorbronsdon-skills').mkdir(parents=True)
            (host / 'plugins' / 'marketplaces' / 'caveman').mkdir(parents=True)
            (host / 'plugins' / 'marketplaces' / 'conorbronsdon-skills').mkdir(parents=True)
            (host / 'plugins' / 'installed_plugins.json').write_text(json.dumps({
                'version': 2,
                'plugins': {
                    'caveman@caveman': [{'version': '4.0.1'}],
                    'avoid-ai-writing@conorbronsdon-skills': [{'version': '3.38.0'}],
                    'diagram-design@diagram-design': [{'version': '2.6.141'}],
                }
            }))
            (host / 'plugins' / 'known_marketplaces.json').write_text(json.dumps({
                'caveman': {'source': {'source': 'github', 'repo': 'JuliusBrussee/caveman'}},
                'conorbronsdon-skills': {'source': {'source': 'github', 'repo': 'conorbronsdon/avoid-ai-writing'}},
                'diagram-design': {'source': {'source': 'github', 'repo': 'cathrynlavery/diagram-design'}},
            }))
            (host / 'settings.json').write_text(json.dumps({
                'enabledPlugins': {
                    'caveman@caveman': True,
                    'avoid-ai-writing@conorbronsdon-skills': True,
                    'anti-ai-writing@anti-ai-writing': True,
                    'diagram-design@diagram-design': True,
                }
            }))

            prof.mkdir(parents=True)
            (prof / 'settings.json').write_text(json.dumps({
                'model': 'gemini-4-hydrogen-medium',
                'enabledPlugins': {'cc-suite@huangzigen666': True},
            }))
            (prof / 'plugins').mkdir(parents=True)
            (prof / 'plugins' / 'installed_plugins.json').write_text(json.dumps({
                'version': 2,
                'plugins': {'cc-suite@huangzigen666': [{'version': '2.6.0'}]},
            }))

            sl = str(ROOT / 'clhub-statusline.sh')
            profile_sync.sync_profile(str(prof), sl, str(host))

            settings = json.loads((prof / 'settings.json').read_text())
            self.assertEqual(settings['model'], 'gemini-4-hydrogen-medium')
            self.assertEqual(settings['statusLine']['command'], f'bash "{sl}"')
            self.assertTrue(settings['enabledPlugins']['cc-suite@huangzigen666'])
            self.assertTrue(settings['enabledPlugins']['caveman@caveman'])
            self.assertTrue(settings['enabledPlugins']['avoid-ai-writing@conorbronsdon-skills'])
            self.assertNotIn('anti-ai-writing@anti-ai-writing', settings['enabledPlugins'])
            self.assertNotIn('diagram-design@diagram-design', settings['enabledPlugins'])

            installed = json.loads((prof / 'plugins' / 'installed_plugins.json').read_text())['plugins']
            self.assertIn('cc-suite@huangzigen666', installed)
            self.assertIn('caveman@caveman', installed)
            self.assertIn('avoid-ai-writing@conorbronsdon-skills', installed)
            self.assertNotIn('diagram-design@diagram-design', installed)
            self.assertTrue((prof / 'skills').is_symlink())
            self.assertTrue((prof / 'CLAUDE.md').is_symlink())

    def test_statusline_renders_project_name_with_and_without_caveman(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'profile'
            cfg.mkdir()
            env = dict(os.environ, CLAUDE_CONFIG_DIR=str(cfg), HOME=tmp)
            payload = json.dumps({'workspace': {'project_dir': '/tmp/my-cool-project'}})
            res = subprocess.run(
                ['bash', str(ROOT / 'clhub-statusline.sh')],
                input=payload, text=True, capture_output=True, env=env, check=True,
            )
            self.assertIn('[my-cool-project]', res.stdout)

            # With caveman active flag and hook script present
            hooks_dir = Path(tmp) / '.claude' / 'hooks'
            hooks_dir.mkdir(parents=True)
            real_hook = Path.home() / '.claude' / 'hooks' / 'caveman-statusline.sh'
            if real_hook.exists():
                (hooks_dir / 'caveman-statusline.sh').write_text(real_hook.read_text())
                (cfg / '.caveman-active').write_text('full')
                res2 = subprocess.run(
                    ['bash', str(ROOT / 'clhub-statusline.sh')],
                    input=payload, text=True, capture_output=True, env=env, check=True,
                )
                self.assertIn('[CAVEMAN]', res2.stdout)
                self.assertIn('[my-cool-project]', res2.stdout)

    def test_statusline_shows_agy_account_and_cooldown_only_for_agy_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            agy_cfg = tmp_path / '.claude-agy'
            ds_cfg = tmp_path / '.claude-deepseek'
            agy_cfg.mkdir()
            ds_cfg.mkdir()
            acc_dir = tmp_path / 'accounts'
            (acc_dir / 'account2' / '.gemini' / 'antigravity-cli').mkdir(parents=True)
            quota_path = agy_cfg / 'quota.json'
            payload = json.dumps({
                'model': {'id': 'gemini-4-hydrogen-medium'},
                'workspace': {'project_dir': '/tmp/demo-proj'},
            })

            # 1. default active
            env1 = dict(os.environ, CLAUDE_CONFIG_DIR=str(agy_cfg), CLHUB_AGY_ACCOUNTS_DIR=str(acc_dir),
                        CLHUB_AGY_STATE_FILE=str(quota_path), HOME=tmp)
            r1 = subprocess.run(['bash', str(ROOT / 'clhub-statusline.sh')],
                                input=payload, text=True, capture_output=True, env=env1, check=True)
            self.assertIn('[AGY:default]', r1.stdout)
            self.assertIn('[demo-proj]', r1.stdout)

            # 2. default cooled down -> shows account2 + cooldown
            quota_path.write_text(json.dumps({
                'models': {'gemini-4-hydrogen-medium': {'reset_at': time.time() + 1800}},
                'accounts': {'default': {'gemini-4-hydrogen-medium': {'reset_at': time.time() + 1800}}},
            }))
            r2 = subprocess.run(['bash', str(ROOT / 'clhub-statusline.sh')],
                                input=payload, text=True, capture_output=True, env=env1, check=True)
            self.assertIn('[AGY:account2 (default冷却', r2.stdout)

            # 3. non-agy profile does not render AGY badge
            env_ds = dict(env1, CLAUDE_CONFIG_DIR=str(ds_cfg))
            r3 = subprocess.run(['bash', str(ROOT / 'clhub-statusline.sh')],
                                input=payload, text=True, capture_output=True, env=env_ds, check=True)
            self.assertNotIn('[AGY:', r3.stdout)
            self.assertIn('[demo-proj]', r3.stdout)

    def test_preferred_account_orders_bridge_and_statusline(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            acc_dir = tmp_path / 'accounts'
            (acc_dir / 'account2' / '.gemini' / 'antigravity-cli').mkdir(parents=True)
            pref_file = tmp_path / 'preferred_account'
            pref_file.write_text('account2\n')
            agy_cfg = tmp_path / '.claude-agy'
            agy_cfg.mkdir()

            orig_acc = os.environ.get('CLHUB_AGY_ACCOUNTS_DIR')
            orig_pref = os.environ.get('CLHUB_AGY_PREFERRED_FILE')
            os.environ['CLHUB_AGY_ACCOUNTS_DIR'] = str(acc_dir)
            os.environ['CLHUB_AGY_PREFERRED_FILE'] = str(pref_file)
            try:
                ordered = [a['id'] for a in bridge.get_agy_accounts()]
                self.assertEqual(ordered, ['account2', 'default'])
            finally:
                if orig_acc is None: os.environ.pop('CLHUB_AGY_ACCOUNTS_DIR', None)
                else: os.environ['CLHUB_AGY_ACCOUNTS_DIR'] = orig_acc
                if orig_pref is None: os.environ.pop('CLHUB_AGY_PREFERRED_FILE', None)
                else: os.environ['CLHUB_AGY_PREFERRED_FILE'] = orig_pref

            env = dict(os.environ, CLAUDE_CONFIG_DIR=str(agy_cfg), CLHUB_AGY_ACCOUNTS_DIR=str(acc_dir),
                       CLHUB_AGY_PREFERRED_FILE=str(pref_file), HOME=tmp)
            payload = json.dumps({'workspace': {'project_dir': '/tmp/demo-proj'}})
            res = subprocess.run(['bash', str(ROOT / 'clhub-statusline.sh')],
                                 input=payload, text=True, capture_output=True, env=env, check=True)
            self.assertIn('[AGY:account2]', res.stdout)

    def test_statusline_shows_agy_quota_and_isolates_3p_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            agy_cfg = tmp_path / '.claude-agy'
            agy_cfg.mkdir()
            acc_dir = tmp_path / 'accounts'
            (acc_dir / 'account2' / '.gemini' / 'antigravity-cli').mkdir(parents=True)

            quota_path = agy_cfg / 'quota.json'
            future = time.time() + 7200
            # Both accounts have 3p (Claude) cooling, while Gemini is healthy
            quota_path.write_text(json.dumps({
                'models': {'claude-opus-5-5-high': {'reset_at': future}},
                'accounts': {
                    'default': {'claude-opus-5-5-high': {'reset_at': future}},
                    'account2': {'claude-opus-5-5-high': {'reset_at': future}},
                },
            }))
            (agy_cfg / 'agy_accounts_meta.json').write_text(json.dumps({
                'version': 1,
                'accounts': {
                    'default': {'note': '主号'},
                    'account2': {'note': '备用号'},
                },
            }))
            (agy_cfg / 'usage-snapshot.json').write_text(json.dumps({
                'schema_version': 1,
                'accounts': {
                    'default': {
                        'status': 'ok',
                        'disabled': False,
                        'fetched_at': time.time(),
                        'buckets': {
                            'gemini-5h': {'remaining_fraction': 0.79, 'disabled': False},
                            'gemini-weekly': {'remaining_fraction': 0.45, 'disabled': False},
                            '3p-5h': {'remaining_fraction': 1.0, 'disabled': True},
                            '3p-weekly': {'remaining_fraction': 0.0, 'disabled': False},
                        },
                    },
                    'account2': {
                        'status': 'ok',
                        'disabled': False,
                        'fetched_at': time.time(),
                        'buckets': {
                            'gemini-5h': {'remaining_fraction': 1.0, 'disabled': False},
                            'gemini-weekly': {'remaining_fraction': 1.0, 'disabled': False},
                            '3p-5h': {'remaining_fraction': 1.0, 'disabled': True},
                            '3p-weekly': {'remaining_fraction': 0.0, 'disabled': False},
                        },
                    },
                },
            }))

            env = dict(
                os.environ,
                CLAUDE_CONFIG_DIR=str(agy_cfg),
                CLHUB_AGY_ACCOUNTS_DIR=str(acc_dir),
                CLHUB_AGY_STATE_FILE=str(quota_path),
                HOME=tmp,
            )

            # 1. Gemini model must NOT be falsely marked cooling by 3p cooldown, and must render quota
            gem_payload = json.dumps({
                'model': {'id': 'gemini-4-neon-high'},
                'workspace': {'project_dir': '/tmp/demo-proj'},
            })
            r_gem = subprocess.run(
                ['bash', str(ROOT / 'clhub-statusline.sh')],
                input=gem_payload, text=True, capture_output=True, env=env, check=True,
            )
            self.assertIn('[AGY:default(主号) · 5h 79% wk 45%]', r_gem.stdout)
            self.assertNotIn('全部冷却', r_gem.stdout)

            # 2. 3p (Claude) model correctly shows all-cooling + 3p weekly 0%
            p3_payload = json.dumps({
                'model': {'id': 'claude-opus-5-5-high'},
                'workspace': {'project_dir': '/tmp/demo-proj'},
            })
            r_3p = subprocess.run(
                ['bash', str(ROOT / 'clhub-statusline.sh')],
                input=p3_payload, text=True, capture_output=True, env=env, check=True,
            )
            self.assertIn('[AGY:全部冷却 (', r_3p.stdout)
            self.assertIn('wk 0%', r_3p.stdout)

            # 3. Low-watermark rotation hint appears when active account drops below trigger
            (agy_cfg / 'rotation-rules.json').write_text(json.dumps({
                'schema_version': 1,
                'rules': [{
                    'id': 'gemini-low-watermark',
                    'enabled': True,
                    'group': 'gemini',
                    'trigger_remaining_lte': 50,
                    'target_remaining_gte': 80,
                }],
            }))
            r_hint = subprocess.run(
                ['bash', str(ROOT / 'clhub-statusline.sh')],
                input=gem_payload, text=True, capture_output=True, env=env, check=True,
            )
            self.assertIn('建议切→account2', r_hint.stdout)


class AgyMultiAccountFailoverTests(unittest.TestCase):
    def test_failover_to_second_account_on_quota_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            acc_dir = tmp_path / 'accounts'
            acc2_cli = acc_dir / 'account2' / '.gemini' / 'antigravity-cli'
            acc2_cli.mkdir(parents=True)
            (acc2_cli / 'jetski_state.pbtxt').write_text('ok')

            fake_agy = tmp_path / 'fake-agy'
            log_file = tmp_path / 'calls.log'
            fake_agy.write_text(f'''#!/usr/bin/env python3
import json, os, sys
home = os.environ.get("HOME", "")
with open({str(log_file)!r}, "a") as f:
    f.write(home + "|" + os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "") + "\\n")
if "account2" in home:
    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "FROM_ACCOUNT_2"}}}}))
    sys.exit(0)
sys.stderr.write("RESOURCE_EXHAUSTED: quota reached. Resets in 10m")
sys.exit(1)
''')
            fake_agy.chmod(0o700)

            state_file = tmp_path / 'quota.json'
            token_file = tmp_path / 'bridge_token'
            token_file.write_text('test-token')

            pref_file = tmp_path / 'preferred_account'
            orig_env = {k: os.environ.get(k) for k in ('CLHUB_AGY_ACCOUNTS_DIR', 'CLHUB_AGY_STATE_FILE', 'CLHUB_AGY_PREFERRED_FILE', 'CLHUB_FALLBACK_PROVIDER', 'AGY_CLI_FORCE_FILE_TOKEN_STORAGE')}
            orig_agy_bin = bridge.AGY_BIN
            orig_token_file = bridge.TOKEN_FILE
            os.environ['CLHUB_AGY_ACCOUNTS_DIR'] = str(acc_dir)
            os.environ['CLHUB_AGY_STATE_FILE'] = str(state_file)
            os.environ['CLHUB_AGY_PREFERRED_FILE'] = str(pref_file)
            os.environ['CLHUB_FALLBACK_PROVIDER'] = 'none'
            os.environ.pop('AGY_CLI_FORCE_FILE_TOKEN_STORAGE', None)
            bridge.AGY_BIN = str(fake_agy)
            bridge.TOKEN_FILE = str(token_file)

            server = HTTPServer(('127.0.0.1', 0), bridge.ClagyHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                req_body = json.dumps({
                    'model': 'gemini-4-hydrogen-medium',
                    'stream': False,
                    'messages': [{'role': 'user', 'content': 'hi'}],
                }).encode()
                headers = {'Content-Type': 'application/json', 'Authorization': f'Bearer {bridge.get_or_create_bridge_token()}'}

                # First request: default hits 429 -> fails over to account2
                req1 = urllib.request.Request(f'http://127.0.0.1:{port}/v1/messages', data=req_body, headers=headers, method='POST')
                with urllib.request.urlopen(req1, timeout=10) as resp1:
                    data1 = json.loads(resp1.read().decode())
                self.assertEqual(data1['content'][0]['text'], 'FROM_ACCOUNT_2')

                # Second request: default is cached as cooled down -> skips directly to account2
                req2 = urllib.request.Request(f'http://127.0.0.1:{port}/v1/messages', data=req_body, headers=headers, method='POST')
                with urllib.request.urlopen(req2, timeout=10) as resp2:
                    data2 = json.loads(resp2.read().decode())
                self.assertEqual(data2['content'][0]['text'], 'FROM_ACCOUNT_2')

                calls = log_file.read_text().strip().splitlines()
                self.assertEqual(len(calls), 3)  # call1(default fail), call1(account2 ok), call2(account2 ok)
                self.assertTrue(calls[0].endswith('|1'))
                self.assertIn('account2', calls[1])
                self.assertTrue(calls[1].endswith('|1'))
                self.assertIn('account2', calls[2])
                self.assertTrue(calls[2].endswith('|1'))
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
                bridge.AGY_BIN = orig_agy_bin
                bridge.TOKEN_FILE = orig_token_file
                for k, v in orig_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


class BridgeStopTests(unittest.TestCase):
    def test_stop_falls_back_to_health_pid_when_pid_file_missing(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]

        with tempfile.TemporaryDirectory() as tmp:
            ready_file = Path(tmp) / 'ready'
            fake_server = Path(tmp) / 'no_pidfile_bridge.py'
            fake_server.write_text(
                'import json, os, signal, sys\n'
                'from http.server import BaseHTTPRequestHandler, HTTPServer\n'
                'port, ready_path = int(sys.argv[1]), sys.argv[2]\n'
                'class H(BaseHTTPRequestHandler):\n'
                '    def do_GET(self):\n'
                '        self.send_response(200)\n'
                '        self.end_headers()\n'
                '        self.wfile.write(json.dumps({"status":"clhub","pid":os.getpid(),"active_requests":0}).encode())\n'
                '    def log_message(self, *args): pass\n'
                'srv = HTTPServer(("127.0.0.1", port), H)\n'
                'open(ready_path, "w").close()\n'
                'signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))\n'
                'try:\n'
                '    srv.serve_forever()\n'
                'except KeyboardInterrupt:\n'
                '    pass\n'
                'finally:\n'
                '    srv.server_close()\n'
            )
            proc = subprocess.Popen([sys.executable, str(fake_server), str(port), str(ready_file)])
            reaper = threading.Thread(target=proc.wait, daemon=True)
            try:
                for _ in range(40):
                    if ready_file.exists():
                        break
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists())
                reaper.start()

                env = dict(os.environ, HOME=tmp, CLHUB_STOP_TIMEOUT='1.0')
                res = subprocess.run(
                    [sys.executable, str(ROOT / 'bridge.py'), '--stop', '--port', str(port)],
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn('/health PID', res.stdout)
                reaper.join(timeout=3)
                self.assertEqual(proc.returncode, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                reaper.join(timeout=3)

    def test_stop_escalates_to_sigkill_when_sigterm_ignored(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / '.claude-agy'
            state_dir.mkdir(mode=0o700)
            pid_file = state_dir / f'bridge_{port}.pid'
            ready_file = Path(tmp) / 'ready'
            stubborn_server = Path(tmp) / 'stubborn_bridge.py'
            stubborn_server.write_text(
                'import os, signal, sys, time\n'
                'pid_path, ready_path = sys.argv[1], sys.argv[2]\n'
                'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                'with open(pid_path, "w") as f: f.write(str(os.getpid()))\n'
                'open(ready_path, "w").close()\n'
                'while True:\n'
                '    time.sleep(1)\n'
            )
            proc = subprocess.Popen([sys.executable, str(stubborn_server), str(pid_file), str(ready_file)])
            reaper = threading.Thread(target=proc.wait, daemon=True)
            try:
                for _ in range(40):
                    if ready_file.exists():
                        break
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists())
                reaper.start()

                env = dict(os.environ, HOME=tmp, CLHUB_STOP_TIMEOUT='0.3')
                res = subprocess.run(
                    [sys.executable, str(ROOT / 'bridge.py'), '--stop', '--port', str(port)],
                    env=env, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn('SIGKILL', res.stdout)
                reaper.join(timeout=3)
                self.assertEqual(proc.returncode, -signal.SIGKILL)
                self.assertFalse(pid_file.exists())
            finally:
                if proc.poll() is None:
                    proc.kill()
                reaper.join(timeout=3)


if __name__ == '__main__': unittest.main()

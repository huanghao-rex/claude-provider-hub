"""Exercise the launcher's embedded helpers with temporary files and fake CLI."""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent
SOURCE = (ROOT / 'clhub').read_text()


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
        code = embedded('if [ "$ID" = "agy" ]; then\n  python3 - "$PROFILE" << \'EOF\'')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'settings.json'
            path.write_text(json.dumps({'model':'gemini-4-argon-high','hooks':{'keep':[]}}))
            result = subprocess.run([sys.executable, '-c', code, tmp], capture_output=True)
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
            server.fingerprint = hashlib.sha256((ROOT/'bridge.py').read_bytes()).hexdigest()
            self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__': unittest.main()

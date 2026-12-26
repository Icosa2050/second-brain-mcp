import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import requests
from second_brain_mcp import server


@contextmanager
def transport(status=200, payload=None, reason='test-token server detail'):
    """Keep Requests preparation/auth real; replace only external HTTP I/O."""
    sent = []
    def send(session, request, **kwargs):
        sent.append((request, kwargs))
        response = requests.Response()
        response.status_code = status
        response.reason = reason
        response.url = request.url
        response.request = request
        response._content = json.dumps(payload or {'ok': True, 'results': []}).encode()
        return response
    with patch.object(requests.Session, 'send', send):
        yield sent


class AuthTests(unittest.TestCase):
    def test_unset_preserves_no_auth(self):
        with patch.multiple(server, TOKEN='', API_KEY=''):
            self.assertEqual(server._request_headers(), {})

    def test_unset_preserves_legacy_key(self):
        with patch.multiple(server, TOKEN='', API_KEY='legacy-test', API_KEY_HEADER='X-Second-Brain-Key'):
            self.assertEqual(server._request_headers(), {'X-Second-Brain-Key': 'legacy-test'})

    def test_bearer_and_legacy_coexist(self):
        with patch.multiple(server, TOKEN='test-token', API_KEY='legacy-test', API_KEY_HEADER='X-Second-Brain-Key'), transport() as sent:
            server._get('/api/recent', {})
        self.assertEqual(sent[0][0].headers['Authorization'], 'Bearer test-token')
        self.assertEqual(sent[0][0].headers['X-Second-Brain-Key'], 'legacy-test')

    def test_bearer_overrides_legacy_authorization_case_insensitively(self):
        for name in ['authorization', 'AUTHORIZATION', 'aUtHoRiZaTiOn']:
            with self.subTest(name=name), patch.multiple(server, TOKEN='test-token', API_KEY='legacy-test', API_KEY_HEADER=name), transport() as sent:
                server._get('/api/recent', {})
                self.assertEqual(sent[0][0].headers['Authorization'], 'Bearer test-token')

    def test_all_requests_include_token(self):
        with patch.multiple(server, TOKEN='test-token', API_KEY=''), transport() as sent:
            for method, path in [('GET', '/api/recent'), ('GET', '/api/projects'),
                                 ('POST', '/api/recall'), ('POST', '/api/remember'),
                                 ('POST', '/api/retag'), ('POST', '/api/forget')]:
                server._request(method, path)
        self.assertEqual(len(sent), 6)
        self.assertTrue(all(request.headers['Authorization'] == 'Bearer test-token' for request, _ in sent))

    def test_netrc_cannot_replace_bearer_and_proxy_settings_survive(self):
        for entry in ['machine gateway.example.test login user password netrc-secret',
                      'default login user password netrc-secret']:
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as directory:
                netrc = Path(directory)/'netrc'
                netrc.write_text(entry+'\n')
                netrc.chmod(0o600)
                with patch.dict(os.environ, {'NETRC': str(netrc), 'HTTP_PROXY': 'http://proxy.example.test', 'NO_PROXY': ''}), patch.multiple(
                        server, TOKEN='test-token', API_KEY='', BASE_URL='http://gateway.example.test'), transport() as sent:
                    server._get('/api/recent', {})
                self.assertEqual(sent[0][0].headers['Authorization'], 'Bearer test-token')
                self.assertEqual(sent[0][1]['proxies']['http'], 'http://proxy.example.test')

    def test_unset_token_preserves_netrc_auth(self):
        with tempfile.TemporaryDirectory() as directory:
            netrc = Path(directory)/'netrc'
            netrc.write_text('machine gateway.example.test login user password pass\n')
            with patch.dict(os.environ, {'NETRC': str(netrc)}), patch.multiple(
                    server, TOKEN='', API_KEY='', BASE_URL='http://gateway.example.test'), transport() as sent:
                server._get('/api/recent', {})
            self.assertEqual(sent[0][0].headers['Authorization'], 'Basic dXNlcjpwYXNz')

    def test_real_http_auth_error_is_actionable_without_token_or_server_detail(self):
        for status in [401, 403]:
            with self.subTest(status=status), patch.multiple(server, TOKEN='test-token', API_KEY=''), transport(status):
                with self.assertRaises(RuntimeError) as error:
                    server._get('/api/recent', {})
                message = str(error.exception)
                self.assertIn(f'gateway rejected credentials ({status})', message)
                self.assertIn('SECOND_BRAIN_TOKEN', message)
                self.assertIn('GET /api/recent', message)
                formatted = ''.join(traceback.format_exception(error.exception))
                self.assertNotIn('test-token', formatted)
                self.assertNotIn('server detail', formatted)

    def test_other_http_errors_include_status_and_path(self):
        with transport(503):
            with self.assertRaisesRegex(RuntimeError, r'GET /api/projects.*503'):
                server._get('/api/projects', {})

    def test_auth_failures_do_not_fall_back(self):
        calls = [(lambda: server.recall_for_project('demo', 'query'), 'POST /api/recall'),
                 (lambda: server.recent_for_project('demo'), 'GET /api/recent'),
                 (server.list_projects, 'GET /api/projects')]
        for status in [401, 403]:
            for call, path in calls:
                with self.subTest(status=status, path=path), transport(status) as sent:
                    with self.assertRaises(RuntimeError) as error:
                        call()
                    self.assertEqual(len(sent), 1)
                    self.assertIn(path, str(error.exception))
                    self.assertIn(str(status), str(error.exception))

    def test_older_gateway_fallback_remains_available(self):
        for call, path in [(lambda: server.recall_for_project('demo', 'query'), '/api/recall'),
                           (lambda: server.recent_for_project('demo'), '/api/recent'),
                           (server.list_projects, '/api/projects')]:
            with self.subTest(path=path):
                count = 0
                def send(session, request, **kwargs):
                    nonlocal count
                    count += 1
                    response = requests.Response()
                    response.status_code = 404 if count == 1 else 200
                    response.url = request.url
                    response.request = request
                    response._content = b'{"ok":true,"results":[{"id":"1","tags":["project:demo"]}]}'
                    return response
                with patch.object(requests.Session, 'send', send):
                    result = call()
                self.assertTrue(result['strategy'].startswith('fallback-'))
                self.assertEqual(count, 2)


class TokenEnvironmentTests(unittest.TestCase):
    def load(self, value):
        env = dict(os.environ, SECOND_BRAIN_TIMEOUT_SECONDS='20')
        if value is None:
            env.pop('SECOND_BRAIN_TOKEN', None)
        else:
            env['SECOND_BRAIN_TOKEN'] = value
        return subprocess.run([sys.executable, '-c',
            'import json; from second_brain_mcp import server; print(json.dumps(server.TOKEN))'],
            env=env, text=True, capture_output=True, timeout=20)

    def test_missing_token_is_unset(self):
        result = self.load(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), '')

    def test_token_loaded_and_outer_whitespace_stripped(self):
        result = self.load('  test-token \t')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), 'test-token')

    def test_whitespace_only_is_unset(self):
        result = self.load(' \t\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), '')

    def test_bearer_prefix_is_normalized(self):
        for value in ['Bearer test-token', ' bearer test-token ']:
            with self.subTest(value=value):
                result = self.load(value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), 'test-token')

    def test_non_latin1_token_fails_clearly_without_echo(self):
        value = 'private-test-\u201ctoken'
        result = self.load(value)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SECOND_BRAIN_TOKEN', result.stderr)
        self.assertIn('Latin-1', result.stderr)
        self.assertNotIn(value, result.stdout+result.stderr)

    def test_embedded_control_characters_fail_without_echo(self):
        value = 'private-test\ninvalid'
        result = self.load(value)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SECOND_BRAIN_TOKEN', result.stderr)
        self.assertNotIn(value, result.stdout+result.stderr)

    def test_empty_bearer_scheme_fails_without_echo(self):
        for value in ['Bearer', 'Bearer   ', 'bearer']:
            with self.subTest(value=value):
                result = self.load(value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ValueError: SECOND_BRAIN_TOKEN', result.stderr)
                self.assertIn('nonempty', result.stderr)
                self.assertNotIn(value, result.stdout+result.stderr)

    def test_repeated_scheme_fails_without_echo(self):
        for value in ['Bearer Bearer', 'bearer  BEARER', ' Bearer Bearer ']:
            with self.subTest(value=value):
                result = self.load(value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ValueError: SECOND_BRAIN_TOKEN', result.stderr)
                self.assertIn('nonempty', result.stderr)
                self.assertNotIn(value.strip(), result.stdout+result.stderr)

    def test_internal_whitespace_fails_without_echo(self):
        for value in ['private-test token', 'Bearer private-test token', 'Bearer Bearer private-test',
                      'private-test\xa0token']:
            with self.subTest(value=value):
                result = self.load(value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ValueError: SECOND_BRAIN_TOKEN', result.stderr)
                self.assertIn('whitespace', result.stderr)
                self.assertNotIn('private-test', result.stdout+result.stderr)

    def test_c1_controls_fail_at_load_without_echo(self):
        for value in ['private-test\x80token', 'private-test\x85token',
                      'private-test\x9ftoken', '\x85test-token', 'test-token\x85', '\x85']:
            with self.subTest(value=repr(value)):
                result = self.load(value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ValueError: SECOND_BRAIN_TOKEN', result.stderr)
                self.assertIn('control characters', result.stderr)
                self.assertNotIn(value, result.stdout+result.stderr)

    def test_entire_c1_range_is_rejected(self):
        for codepoint in range(0x80, 0xa0):
            with self.subTest(codepoint=codepoint), patch.dict(
                    os.environ, {'SECOND_BRAIN_TOKEN': 'test-'+chr(codepoint)+'-token'}):
                with self.assertRaisesRegex(ValueError, 'SECOND_BRAIN_TOKEN.*control characters'):
                    server._load_token()

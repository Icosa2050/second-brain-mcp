import unittest
from unittest.mock import Mock, patch
from second_brain_mcp import server


class AuthTests(unittest.TestCase):
    def test_unset_preserves_no_auth(self):
        with patch.multiple(server, TOKEN='', API_KEY=''):
            self.assertEqual(server._request_headers(), {})

    def test_unset_preserves_legacy_key(self):
        with patch.multiple(server, TOKEN='', API_KEY='legacy-test', API_KEY_HEADER='X-Second-Brain-Key'):
            self.assertEqual(server._request_headers(), {'X-Second-Brain-Key': 'legacy-test'})

    def test_bearer_and_legacy_coexist(self):
        with patch.multiple(server, TOKEN='test-token', API_KEY='legacy-test', API_KEY_HEADER='X-Second-Brain-Key'):
            self.assertEqual(server._request_headers(), {
                'Authorization': 'Bearer test-token', 'X-Second-Brain-Key': 'legacy-test'})

    def test_bearer_overrides_legacy_authorization(self):
        with patch.multiple(server, TOKEN='test-token', API_KEY='legacy-test', API_KEY_HEADER='authorization'):
            self.assertEqual(server._request_headers(), {'Authorization': 'Bearer test-token'})

    def test_all_requests_include_token(self):
        response = Mock()
        response.json.return_value = {'ok': True}
        with patch.multiple(server, TOKEN='test-token', API_KEY=''), patch.object(
                server.requests, 'request', return_value=response) as request:
            for method, path in [('GET', '/api/recent'), ('GET', '/api/projects'),
                                 ('POST', '/api/recall'), ('POST', '/api/remember'),
                                 ('POST', '/api/retag'), ('POST', '/api/forget')]:
                server._request(method, path)
                self.assertEqual(request.call_args.kwargs['headers'], {'Authorization': 'Bearer test-token'})

    def test_errors_do_not_include_token(self):
        with patch.multiple(server, TOKEN='test-token', API_KEY=''), patch.object(
                server.requests, 'request', side_effect=server.requests.HTTPError('sensitive-server-message')):
            with self.assertRaises(RuntimeError) as error:
                server._get('/api/recent', {})
            self.assertNotIn('test-token', str(error.exception))
            self.assertNotIn('sensitive-server-message', str(error.exception))

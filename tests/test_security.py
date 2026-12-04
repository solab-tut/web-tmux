import json
import os
import unittest
from unittest.mock import patch

os.environ.setdefault(
    'WEB_TMUX_ALLOWED_ORIGINS', 'https://host.example.ts.net:8766'
)
os.environ.setdefault('WEB_TMUX_TAILSCALE_USERS', 'owner@example.com')

import server
from web_security import AccessController


class AccessControllerTest(unittest.TestCase):
    def setUp(self):
        self.now = [1_000_000]
        self.controller = AccessController(
            ('https://host.example.ts.net:8766',),
            ('owner@example.com',),
            secret=b'x' * 32,
            now=lambda: self.now[0],
        )

    def test_remote_session_requires_allowed_tailscale_identity(self):
        context, reason = self.controller.authorize_http(
            'host.example.ts.net:8766', 'owner@example.com'
        )
        self.assertIsNotNone(context)
        self.assertEqual(reason, '')
        cookie_header = self.controller.session_cookie(context)
        self.assertIn('Secure', cookie_header)
        cookie = cookie_header.split(';', 1)[0]

        accepted, _ = self.controller.authorize_websocket(
            origin_value='https://host.example.ts.net:8766',
            host='host.example.ts.net:8766',
            tailscale_login='intruder@example.com',
            cookie_header=cookie,
        )
        self.assertIsNone(accepted)

        accepted, reason = self.controller.authorize_websocket(
            origin_value='https://host.example.ts.net:8766',
            host='host.example.ts.net:8766',
            tailscale_login='owner@example.com',
            cookie_header=cookie,
        )
        self.assertEqual(reason, '')
        self.assertEqual(accepted.identity, 'owner@example.com')

    def test_websocket_must_come_to_the_page_own_port(self):
        context, _ = self.controller.authorize_http(
            'host.example.ts.net:8766', 'owner@example.com'
        )
        cookie = self.controller.session_cookie(context).split(';', 1)[0]
        for host in ('host.example.ts.net:8765', 'host.example.ts.net', 'other.example:8766'):
            with self.subTest(host=host):
                accepted, reason = self.controller.authorize_websocket(
                    origin_value='https://host.example.ts.net:8766',
                    host=host,
                    tailscale_login='owner@example.com',
                    cookie_header=cookie,
                )
                self.assertIsNone(accepted)
                self.assertEqual(reason, 'host does not match origin')

    def test_http_rejection_says_which_setting_to_check(self):
        cases = (
            ('evil.example:8766', 'owner@example.com', 'host not allowed'),
            ('host.example.ts.net:8765', 'owner@example.com', 'host not allowed'),
            ('host.example.ts.net:8766', None, 'missing tailscale identity'),
            ('host.example.ts.net:8766', '  ', 'missing tailscale identity'),
            ('host.example.ts.net:8766', 'intruder@example.com', 'tailscale user not allowed'),
        )
        for host, login, expected in cases:
            with self.subTest(host=host, login=login):
                context, reason = self.controller.authorize_http(host, login)
                self.assertIsNone(context)
                self.assertEqual(reason, expected)

    def test_csp_names_the_page_own_port_for_the_websocket(self):
        self.assertEqual(self.controller.csp_connect_sources, ('wss://host.example.ts.net:8766',))

    def test_cookie_tampering_expiry_and_host_binding(self):
        context, _ = self.controller.authorize_http(
            'host.example.ts.net:8766', 'owner@example.com'
        )
        cookie = self.controller.session_cookie(context).split(';', 1)[0]
        self.assertTrue(self.controller.validate_session(cookie, context))
        self.assertFalse(self.controller.validate_session(cookie + 'x', context))

        self.now[0] += self.controller.session_ttl + 1
        self.assertFalse(self.controller.validate_session(cookie, context))

    def test_session_outlives_a_phone_left_alone_for_days(self):
        # A cookie that expires overnight forces the page to make an HTTP
        # request the moment it wakes up, which is when that request is least
        # likely to finish. Days, not hours.
        self.assertGreaterEqual(self.controller.session_ttl, 7 * 24 * 60 * 60)

    def test_invalid_remote_configuration_fails_closed(self):
        with self.assertRaises(ValueError):
            AccessController(('https://host.example.ts.net:8766',), ())

    def test_missing_allowed_origins_fails_closed(self):
        with self.assertRaises(ValueError):
            AccessController()


class MessageValidationTest(unittest.TestCase):
    def setUp(self):
        self.targets = patch.multiple(
            server,
            _allowed_sessions={'local': {'safe'}},
            _allowed_windows={'@1'},
            _allowed_panes={'%1'},
        )
        self.targets.start()

    def tearDown(self):
        self.targets.stop()

    def test_valid_input(self):
        msg = server._validated_message(
            json.dumps({'type': 'input', 'pane': '%1', 'data': 'hello', 'gen': 0})
        )
        self.assertEqual(msg['pane'], '%1')

    def test_tmux_target_injection_is_rejected(self):
        with self.assertRaises(server.PolicyViolation):
            server._validated_message(json.dumps({
                'type': 'input',
                'pane': '%1; kill-server',
                'data': 'x',
            }))

    def test_non_object_unknown_fields_and_wrong_types_are_rejected(self):
        bad_messages = (
            '[]',
            json.dumps({'type': 'get_state', 'extra': True}),
            json.dumps({'type': 'resize', 'cols': '80', 'rows': 24}),
            json.dumps({'type': 'get_history', 'pane': '%1', 'lines': True}),
        )
        for raw in bad_messages:
            with self.subTest(raw=raw):
                with self.assertRaises(server.PolicyViolation):
                    server._validated_message(raw)

    def test_input_size_and_resize_bounds(self):
        with self.assertRaises(server.PolicyViolation):
            server._validated_message(json.dumps({
                'type': 'input',
                'pane': '%1',
                'data': 'x' * (server.MAX_INPUT_BYTES + 1),
                'gen': 0,
            }))
        with self.assertRaises(server.PolicyViolation):
            server._validated_message(json.dumps({
                'type': 'resize',
                'cols': 501,
                'rows': 24,
            }))

    def test_valid_layout_messages(self):
        msg = server._validated_message(json.dumps({'type': 'save_layout', 'name': '作業用'}))
        self.assertEqual(msg['name'], '作業用')
        server._validated_message(json.dumps({'type': 'list_layouts'}))
        server._validated_message(json.dumps({'type': 'delete_layout', 'name': 'a'}))
        server._validated_message(
            json.dumps({'type': 'restore_layout', 'name': 'a', 'mode': 'replace'})
        )
        server._validated_message(
            json.dumps({'type': 'restore_layout', 'name': 'a', 'mode': 'skip'})
        )

    def test_layout_names_are_independent_of_live_sessions(self):
        # A slot names a session that may not exist yet — that is the whole
        # point of restoring it — so _allowed_sessions must not gate these.
        msg = server._validated_message(
            json.dumps({'type': 'restore_layout', 'name': 'not-a-session'})
        )
        self.assertEqual(msg['name'], 'not-a-session')

    def test_bad_layout_messages_are_rejected(self):
        bad_messages = (
            json.dumps({'type': 'save_layout', 'name': ''}),
            json.dumps({'type': 'save_layout', 'name': '   '}),
            json.dumps({'type': 'save_layout', 'name': 'x' * 65}),
            json.dumps({'type': 'save_layout', 'name': 'a\nb'}),
            json.dumps({'type': 'save_layout', 'name': 42}),
            json.dumps({'type': 'save_layout', 'name': 'a', 'overwrite': 'yes'}),
            json.dumps({'type': 'save_layout', 'name': 'a', 'mode': 'replace'}),
            json.dumps({'type': 'restore_layout', 'name': 'a', 'mode': 'nuke'}),
            json.dumps({'type': 'delete_layout'}),
            json.dumps({'type': 'list_layouts', 'name': 'a'}),
        )
        for raw in bad_messages:
            with self.subTest(raw=raw):
                with self.assertRaises(server.PolicyViolation):
                    server._validated_message(raw)


    def test_valid_file_messages(self):
        server._validated_message(json.dumps({'type': 'list_dir', 'host': 'local'}))
        server._validated_message(json.dumps(
            {'type': 'list_dir', 'id': 7, 'host': 'local', 'pane': '%1', 'gen': 0}))
        server._validated_message(json.dumps(
            {'type': 'read_file', 'id': 8, 'host': 'local', 'path': '/etc/hosts'}))
        server._validated_message(json.dumps(
            {'type': 'read_file', 'host': 'local', 'path': '/a.png', 'image': True}))
        # A path the host can't take is answered (invalid_path), not a
        # violation: it can come straight from a listed name.
        server._validated_message(json.dumps(
            {'type': 'read_file', 'host': 'local', 'path': '/tmp/a\nb'}))

    def test_bad_file_messages_are_rejected(self):
        bad_messages = (
            json.dumps({'type': 'list_dir'}),
            json.dumps({'type': 'list_dir', 'host': 'elsewhere'}),
            json.dumps({'type': 'list_dir', 'host': 'local', 'path': 42}),
            json.dumps({'type': 'list_dir', 'host': 'local', 'pane': '%1; kill-server'}),
            json.dumps({'type': 'list_dir', 'host': 'local', 'id': True}),
            json.dumps({'type': 'list_dir', 'host': 'local', 'id': -1}),
            json.dumps({'type': 'list_dir', 'host': 'local', 'id': '1'}),
            json.dumps({'type': 'list_dir', 'host': 'local', 'name': 'x'}),
            json.dumps({'type': 'read_file', 'host': 'local'}),
            json.dumps({'type': 'read_file', 'host': 'local', 'path': '/a', 'pane': '%1'}),
            json.dumps({'type': 'read_file', 'host': 'local', 'path': ['/a']}),
            json.dumps({'type': 'read_file', 'host': 'local', 'path': '/a', 'image': 'yes'}),
            json.dumps({'type': 'list_dir', 'host': 'local', 'image': True}),
        )
        for raw in bad_messages:
            with self.subTest(raw=raw):
                with self.assertRaises(server.PolicyViolation):
                    server._validated_message(raw)

class HeaderAndRateLimitTest(unittest.TestCase):
    def test_security_headers_are_strict(self):
        headers = dict(server._security_headers())
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertNotIn('unsafe-inline', headers['Content-Security-Policy'])
        self.assertEqual(headers['X-Frame-Options'], 'DENY')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        # The page may write the clipboard (copies from pane apps) but never read it.
        self.assertIn('clipboard-read=()', headers['Permissions-Policy'])
        self.assertIn('clipboard-write=(self)', headers['Permissions-Policy'])

    def test_only_the_cookie_response_is_unstored(self):
        # no-store on the shell would disable the back/forward cache, which is
        # what lets a phone come back without touching the network at all.
        auth = dict(server._cache_headers('/auth/session'))
        self.assertIn('no-store', auth['Cache-Control'])

        shell = dict(server._cache_headers('/'))
        self.assertEqual(shell['Cache-Control'], 'no-cache')
        self.assertNotIn('Pragma', shell)

        vendor = dict(server._cache_headers('/vendor/xterm/5.3.0/lib/xterm.js'))
        self.assertIn('immutable', vendor['Cache-Control'])

        for path in ('/auth/session', '/', '/app.js'):
            with self.subTest(path=path):
                self.assertNotIn('Cache-Control', dict(server._security_headers()))

    def test_client_log_rejects_forged_lines(self):
        server._validated_message(json.dumps({'type': 'client_log', 'text': 'ev=visible'}))
        bad = (
            {'type': 'client_log'},
            {'type': 'client_log', 'text': ''},
            {'type': 'client_log', 'text': 'x' * (server.MAX_CLIENT_LOG_CHARS + 1)},
            {'type': 'client_log', 'text': 'ok\nWARNING forged'},
            {'type': 'client_log', 'text': 42},
        )
        for msg in bad:
            with self.subTest(msg=msg):
                with self.assertRaises(server.PolicyViolation):
                    server._validated_message(json.dumps(msg))

    def test_token_bucket_is_bounded(self):
        bucket = server.TokenBucket(rate=1, capacity=2)
        self.assertTrue(bucket.consume())
        self.assertTrue(bucket.consume())
        self.assertFalse(bucket.consume())


if __name__ == '__main__':
    unittest.main()

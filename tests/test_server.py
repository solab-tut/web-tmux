import asyncio
import base64
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from unittest.mock import AsyncMock, patch

os.environ.setdefault(
    'WEB_TMUX_ALLOWED_ORIGINS', 'https://host.example.ts.net:8766'
)
os.environ.setdefault('WEB_TMUX_TAILSCALE_USERS', 'owner@example.com')

from websockets.asyncio.server import serve

import server
import tmux_hosts
from web_security import AccessController


class AuthSessionEndpointTest(unittest.TestCase):
    """The one port, as a browser behind Tailscale Serve sees it: the cookie,
    the static files and the WebSocket upgrade all go through
    server._process_request."""

    ORIGIN = 'https://host.example.ts.net:8766'

    @classmethod
    def setUpClass(cls):
        cls.access = AccessController(
            (cls.ORIGIN,),
            ('owner@example.com',),
            secret=b'z' * 32,
        )
        cls.patcher = patch.object(server, 'ACCESS', cls.access)
        cls.patcher.start()
        cls.loop = asyncio.new_event_loop()
        started = threading.Event()

        async def idle(websocket):
            await websocket.wait_closed()

        async def start():
            cls.listener = await serve(
                idle, '127.0.0.1', 0,
                origins=cls.access.allowed_origin_values,
                process_request=server._process_request,
                server_header=None,
            )
            cls.port = cls.listener.sockets[0].getsockname()[1]

        def run():
            asyncio.set_event_loop(cls.loop)
            cls.loop.run_until_complete(start())
            started.set()
            cls.loop.run_forever()

        cls.thread = threading.Thread(target=run, daemon=True)
        cls.thread.start()
        started.wait(5)

    @classmethod
    def tearDownClass(cls):
        async def stop():
            cls.listener.close()
            await cls.listener.wait_closed()
        asyncio.run_coroutine_threadsafe(stop(), cls.loop).result(5)
        cls.loop.call_soon_threadsafe(cls.loop.stop)
        cls.thread.join(5)
        cls.loop.close()
        cls.patcher.stop()

    def _request(
        self,
        method='GET',
        *,
        path='/auth/session',
        host='host.example.ts.net:8766',
        login='owner@example.com',
        headers=None,
    ):
        conn = HTTPConnection('127.0.0.1', self.port, timeout=5)
        sent = {'Host': host, **(headers or {})}
        if login is not None:
            sent['Tailscale-User-Login'] = login
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in sent.items():
            conn.putheader(name, value)
        conn.endheaders()
        resp = conn.getresponse()
        data = resp.read() if resp.status != 101 else b''
        conn.close()
        return resp, data

    def _cookie(self):
        resp, _ = self._request()
        return resp.getheader('Set-Cookie').split(';', 1)[0]

    def _upgrade(self, path, cookie):
        return self._request(path=path, headers={
            'Upgrade': 'websocket',
            'Connection': 'Upgrade',
            'Sec-WebSocket-Key': base64.b64encode(b'k' * 16).decode(),
            'Sec-WebSocket-Version': '13',
            'Origin': self.ORIGIN,
            **({'Cookie': cookie} if cookie else {}),
        })

    def test_allowed_tailscale_user_gets_cookie(self):
        resp, _ = self._request()
        self.assertEqual(resp.status, 204)
        self.assertIn('web_tmux_session=', resp.getheader('Set-Cookie', ''))
        self.assertIn('Secure', resp.getheader('Set-Cookie', ''))
        self.assertIsNone(resp.getheader('Content-Length'))

    def test_missing_or_wrong_tailscale_user_is_rejected(self):
        resp, _ = self._request(login=None)
        self.assertEqual(resp.status, 403)
        self.assertIsNone(resp.getheader('Set-Cookie'))
        resp, _ = self._request(login='intruder@example.com')
        self.assertEqual(resp.status, 403)
        self.assertIsNone(resp.getheader('Set-Cookie'))

    def test_disallowed_host_is_rejected(self):
        resp, _ = self._request(host='evil.example:8766')
        self.assertEqual(resp.status, 403)

    def test_a_refusal_says_where_to_look_and_names_nothing(self):
        with self.assertLogs(server.log, 'WARNING') as logs:
            resp, body = self._request(path='/', login='intruder@example.com')
        self.assertEqual(resp.status, 403)
        text = body.decode()
        self.assertIn('server.log', text)
        for secret in ('host.example', 'owner@', 'intruder@', 'WEB_TMUX'):
            self.assertNotIn(secret, text)
        self.assertIn('tailscale user not allowed', '\n'.join(logs.output))

    def test_served_files_are_cacheable_but_still_locked_down(self):
        cases = (
            ('/auth/session', 'no-store', True),
            ('/', 'no-cache', False),
            ('/app.js', 'no-cache', False),
            ('/sw.js', 'no-cache', False),
            ('/vendor/xterm/5.3.0/lib/xterm.js', 'immutable', False),
        )
        for path, expected, unstored in cases:
            with self.subTest(path=path):
                resp, _ = self._request(path=path)
                cache_control = resp.getheader('Cache-Control', '')
                self.assertIn(expected, cache_control)
                self.assertEqual('no-store' in cache_control, unstored)
                self.assertIn(
                    "frame-ancestors 'none'",
                    resp.getheader('Content-Security-Policy', ''),
                )

    def test_static_files_arrive_whole_with_their_type(self):
        for path, name, content_type in (
            ('/', 'index.html', 'text/html'),
            ('/app.js', 'app.js', 'javascript'),
            ('/style.css', 'style.css', 'text/css'),
        ):
            with self.subTest(path=path):
                resp, body = self._request(path=path)
                self.assertEqual(resp.status, 200)
                self.assertIn(content_type, resp.getheader('Content-Type', ''))
                with open(os.path.join(server.STATIC_DIR, name), 'rb') as fh:
                    self.assertEqual(body, fh.read())

    def test_unchanged_file_revalidates_without_its_body(self):
        resp, _ = self._request(path='/app.js')
        etag = resp.getheader('ETag')
        self.assertTrue(etag)
        resp, body = self._request(path='/app.js', headers={'If-None-Match': etag})
        self.assertEqual(resp.status, 304)
        self.assertEqual(body, b'')
        resp, _ = self._request(path='/app.js', headers={'If-None-Match': '"stale"'})
        self.assertEqual(resp.status, 200)

    def test_nothing_outside_the_static_files_is_served(self):
        for path in ('/../server.py', '/%2e%2e/server.py', '/vendor/../../server.py',
                     '/vendor/%2e%2e/%2e%2e/server.py', '/..%2fserver.py', '/.git/config',
                     '/vendor', '/vendor/', '/ws', '/missing.js'):
            with self.subTest(path=path):
                resp, _ = self._request(path=path)
                self.assertEqual(resp.status, 404)

    def test_a_symlink_out_of_the_static_files_is_not_followed(self):
        with tempfile.TemporaryDirectory() as root:
            static = os.path.join(root, 'static')
            os.mkdir(static)
            with open(os.path.join(root, 'secret.txt'), 'w') as fh:
                fh.write('no')
            os.symlink(os.path.join(root, 'secret.txt'), os.path.join(static, 'link.txt'))
            with patch.object(server, 'STATIC_DIR', static):
                self.assertIsNone(server._static_file('/link.txt'))

    def test_a_request_that_is_not_get_cannot_get_a_session_cookie(self):
        for method in ('HEAD', 'POST'):
            with self.subTest(method=method), self.assertLogs(server.log, 'WARNING') as logs:
                resp, body = self._request(method=method)
                self.assertEqual(resp.status, 405)
                self.assertEqual(resp.getheader('Allow'), 'GET')
                self.assertIsNone(resp.getheader('Set-Cookie'))
                self.assertEqual(body, b'')
                self.assertEqual(len(logs.records), 1)
                self.assertIn('only GET', logs.output[0])
                self.assertIn(method, logs.output[0])
                self.assertIsNone(logs.records[0].exc_info)

    def test_websocket_upgrades_on_its_path_only(self):
        cookie = self._cookie()
        resp, _ = self._upgrade('/ws', cookie)
        self.assertEqual(resp.status, 101)
        resp, _ = self._upgrade('/ws', None)
        self.assertEqual(resp.status, 403)
        resp, _ = self._upgrade('/', cookie)
        self.assertEqual(resp.status, 404)


class ServiceWorkerShellTest(unittest.TestCase):
    """The worker answers restored tabs from its cache, so its precache list
    has to stay in step with what the page actually loads: a file the page
    pulls in but the worker never cached would be fetched over the network at
    exactly the moment the network is unreliable."""

    def setUp(self):
        with open(os.path.join(server.STATIC_DIR, 'index.html')) as fh:
            self.index = fh.read()
        with open(os.path.join(server.STATIC_DIR, 'sw.js')) as fh:
            self.worker = fh.read()

    def test_precache_covers_every_asset_the_page_loads(self):
        referenced = set(re.findall(r'(?:src|href)="(?!data:|https?:)([^"]+)"', self.index))
        self.assertIn('app.js', referenced)   # the regex still finds things
        cached = set(re.findall(r"'(/[^']*)'", self.worker))
        for asset in sorted(referenced):
            with self.subTest(asset=asset):
                self.assertTrue(
                    os.path.exists(os.path.join(server.STATIC_DIR, asset)),
                    f'{asset} is referenced but missing',
                )
                self.assertIn(f'/{asset}', cached, f'{asset} is not precached')

    def test_the_cookie_endpoint_is_never_served_from_the_cache(self):
        self.assertIn("url.pathname === AUTH_PATH", self.worker)
        self.assertIn(f"AUTH_PATH = '{server.AUTH_PATH}'", self.worker)


NOW = '2026-09-17T13:20:11+09:00'
LAYOUT_SPLIT = '81f0,200x50,0,0[200x25,0,0,0,200x24,0,26,1]'   # 2 panes, one split
LAYOUT_SOLO  = '5963,80x24,0,0,7'                              # 1 pane, no split


def _session(session, *, attached=False, solo=False, host='local'):
    """One entry of a snapshot's `sessions` list, for restore tests."""
    layout = LAYOUT_SOLO if solo else LAYOUT_SPLIT
    panes = [{'cwd': '/', 'active': True}] if solo else \
            [{'cwd': '/', 'active': True}, {'cwd': '/', 'active': False}]
    return {
        'host': host, 'session': session, 'attached': attached,
        'width': 200, 'height': 50, 'pane_order': 'layout', 'active_window': 0,
        'windows': [{'index': 0, 'name': 'w', 'active': True, 'layout': layout, 'panes': panes}],
    }


# 'web' is attached (the one the browser was looking at when it was saved);
# both sessions have a split so a "fail this session's split" test can target
# one without touching the other.
SNAP = {'name': 'slot', 'saved_at': NOW,
        'sessions': [_session('web', attached=True), _session('dev')]}


class RestoreSnapshotTest(unittest.TestCase):
    """Drives _restore_snapshot with tmux stubbed out."""

    def setUp(self):
        self.capture_calls = []
        self.run_calls = []
        self.fail_on = None          # verb that fails on every call
        self.fail_nth = {}           # {verb: 0-based occurrence index that fails}
        self.verb_counts = {}
        # What list-sessions reports. Deliberately disjoint from SNAP's names
        # and from the fake control client's own session by default, so a
        # test has to opt in to a conflict rather than get one by accident.
        self.live = 'other\t0\n'
        self.tmux = _FakeTmuxControl()
        patcher = patch.multiple(
            server,
            tmux=self.tmux,
            _run_tmux_capture=self._capture,
            _run_tmux=self._run,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _capture(self, *args, host=None):
        self.capture_calls.append(list(args))
        verb = args[0]
        if verb == 'list-sessions':
            return 0, self.live
        if verb == self.fail_on:
            return 1, ''
        idx = self.verb_counts.get(verb, 0)
        self.verb_counts[verb] = idx + 1
        if idx == self.fail_nth.get(verb, -1):
            return 1, ''
        if verb == 'new-session':
            return 0, '0\t%10\n'
        if verb in ('new-window', 'split-window'):
            return 0, '%%%d\n' % (10 + len(self.capture_calls))
        return 0, ''

    async def _run(self, *args, host=None):
        self.run_calls.append(list(args))
        return 0

    def restore(self, snap=None, mode='auto'):
        ws = object()
        with patch.object(server, '_send_current_view', _noop):
            return asyncio.run(server._restore_snapshot(ws, snap or SNAP, mode))

    def _verbs(self):
        return [call[0] for call in self.capture_calls]

    def _renames(self):
        return [c for c in self.run_calls if c[0] == 'rename-session']

    def _kills(self):
        return [c for c in self.run_calls if c[0] == 'kill-session']

    def test_restores_every_session_independently(self):
        results = self.restore()

        self.assertEqual(results, [
            {'host': 'local', 'session': 'web', 'target': 'web', 'status': 'restored'},
            {'host': 'local', 'session': 'dev', 'target': 'dev', 'status': 'restored'},
        ])
        self.assertEqual(self._verbs(), [
            'list-sessions',
            'new-session', 'split-window', 'select-layout', 'select-window', 'select-pane',
            'new-session', 'split-window', 'select-layout', 'select-window', 'select-pane',
        ])
        self.assertEqual({r[3] for r in self._renames()}, {'web', 'dev'})
        self.assertEqual(self._kills(), [])

    def test_focuses_the_session_that_was_attached_at_save_time(self):
        self.restore()

        # 'web' was attached=True in the snapshot. The control client (which
        # started on an unrelated session) moves there exactly once, at the
        # very end — not mid-batch as part of either session's own build.
        self.assertEqual(self.tmux.commands, ['switch-client -t "web"'])
        self.assertEqual(self.tmux.session, 'web')

    def test_one_sessions_split_failure_does_not_block_the_other(self):
        self.fail_nth = {'split-window': 0}   # web's only split-window call

        results = self.restore()

        self.assertEqual(results, [
            {'host': 'local', 'session': 'web', 'target': 'web', 'status': 'failed'},
            {'host': 'local', 'session': 'dev', 'target': 'dev', 'status': 'restored'},
        ])
        kills = self._kills()
        self.assertEqual(len(kills), 1)
        self.assertTrue(kills[0][2].startswith('web-tmux-restore-'))
        self.assertEqual([r[3] for r in self._renames()], ['dev'])
        # Focus falls back to the first session that actually came back.
        self.assertEqual(self.tmux.commands, ['switch-client -t "dev"'])
        self.assertEqual(self.tmux.session, 'dev')

    def test_layout_failure_is_not_fatal(self):
        self.fail_on = 'select-layout'

        results = self.restore()

        self.assertEqual([r['status'] for r in results], ['restored', 'restored'])
        self.assertEqual(self._kills(), [])

    def test_all_sessions_failing_leaves_focus_untouched(self):
        self.fail_on = 'split-window'

        results = self.restore()

        self.assertEqual([r['status'] for r in results], ['failed', 'failed'])
        self.assertEqual(self._renames(), [])
        self.assertEqual(self.tmux.commands, [])          # never switched
        self.assertEqual(self.tmux.session, 'scratch')     # left exactly as it was

    def test_websocket_stays_unsubscribed_for_the_whole_batch(self):
        seen_during_batch = []

        async def spy_run(*args, host=None):
            seen_during_batch.append(ws in self.tmux.subscribers)
            self.run_calls.append(list(args))
            return 0

        ws = object()
        self.tmux.subscribers.append(ws)
        with patch.object(server, '_run_tmux', spy_run), \
             patch.object(server, '_send_current_view', _noop):
            asyncio.run(server._restore_snapshot(ws, SNAP, 'auto'))

        self.assertTrue(seen_during_batch)
        self.assertFalse(any(seen_during_batch))    # unsubscribed for every call, not just some
        self.assertIn(ws, self.tmux.subscribers)     # restored afterwards

    def test_replace_kills_only_the_conflicting_sessions(self):
        self.live = 'web\t0\n'   # only 'web' collides; 'dev' does not exist yet

        results = self.restore(mode='replace')

        self.assertEqual([r['target'] for r in results], ['web', 'dev'])
        kills = self._kills()
        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0][2], 'web')

    def test_duplicate_only_renames_the_conflicting_sessions(self):
        self.live = 'web\t0\n'   # only 'web' collides

        results = self.restore(mode='duplicate')

        self.assertEqual([r['target'] for r in results], ['web-2', 'dev'])
        self.assertEqual(self._kills(), [])

    def test_skip_ignores_conflicts_and_restores_only_non_conflicting_sessions(self):
        self.live = 'web\t0\n'   # only 'web' collides

        results = self.restore(mode='skip')

        self.assertEqual(results, [
            {'host': 'local', 'session': 'web', 'target': 'web', 'status': 'skipped'},
            {'host': 'local', 'session': 'dev', 'target': 'dev', 'status': 'restored'},
        ])
        self.assertEqual(self._verbs(), [
            'list-sessions',
            'new-session', 'split-window', 'select-layout', 'select-window', 'select-pane',
        ])
        self.assertEqual([r[3] for r in self._renames()], ['dev'])
        self.assertEqual(self._kills(), [])
        self.assertEqual(self.tmux.commands, ['switch-client -t "dev"'])
        self.assertEqual(self.tmux.session, 'dev')

    def test_duplicate_does_not_collide_with_another_session_in_the_same_batch(self):
        # The snapshot itself holds 'web' and 'web-2'; only 'web' is actually
        # live. Renaming 'web' naively to 'web-2' would land on the batch's
        # OWN 'web-2' entry once that one gets restored.
        snap = {'name': 'slot', 'saved_at': NOW,
                'sessions': [_session('web', attached=True), _session('web-2')]}
        self.live = 'web\t0\n'

        results = self.restore(snap, mode='duplicate')

        self.assertEqual([r['target'] for r in results], ['web-3', 'web-2'])

    def test_switches_before_killing_when_the_target_is_attached(self):
        # The control client is presently attached to 'web' — the session
        # about to be replaced. It must move to the throwaway name before
        # 'web' is killed, or TmuxControl would recreate an empty 'web' out
        # from under the restore (see _ensure_session_exists).
        self.tmux.session = 'web'
        self.live = 'web\t1\n'

        results = self.restore(mode='replace')

        self.assertEqual(results[0], {'host': 'local', 'session': 'web', 'target': 'web', 'status': 'restored'})
        switch = next(c for c in self.tmux.commands if c.startswith('switch-client -t "web-tmux-restore-'))
        temp = switch.split('"')[1]
        kill = next(c for c in self.run_calls if c[0] == 'kill-session')
        self.assertEqual(kill[2], 'web')
        rename = next(c for c in self._renames() if c[2] == temp)
        self.assertEqual(rename[3], 'web')
        self.assertEqual(self.tmux.session, 'web')   # ends back on 'web' after rename


REMOTE = server.TmuxHost('lan-box', 'tmux', '/state/ssh')


class _FakeDirectory:
    def __init__(self, codes=None):
        self.codes = codes or {}
        self.refreshed = []

    async def preflight(self, host):
        return self.codes.get(host.name, '')

    async def refresh(self, name, force=False):
        self.refreshed.append(name)

    async def refresh_all(self, force=False):
        pass

    def set_sessions(self, name, sessions):
        pass

    def snapshot(self):
        return []

    def sessions(self, name):
        return set()

    def disconnect(self, name):
        self.codes[name] = 'disconnected'

    def connect(self, name):
        self.codes.pop(name, None)


class MultiHostRestoreTest(RestoreSnapshotTest):
    """The same stubs, with a second (ssh) host configured."""

    def setUp(self):
        super().setUp()
        self.hosts_seen = []
        self.directory = _FakeDirectory()
        self.dirs = {'local': ({'/'}, '/home/me'), 'lan-box': (set(), '/home/remote')}

        async def existing_dirs(host, cwds):
            return self.dirs.get(host.name)

        patcher = patch.multiple(
            server,
            HOSTS={'local': server.LOCAL_HOST, 'lan-box': REMOTE},
            DIRECTORY=self.directory,
            _existing_dirs=existing_dirs,
            _refresh_hosts_soon=lambda force=False: None,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _capture(self, *args, host=None):
        self.hosts_seen.append((host.name if host else None, args[0]))
        return await super()._capture(*args, host=host)

    def snap(self):
        return {'name': 'slot', 'saved_at': NOW,
                'sessions': [_session('web', attached=True), _session('dev', host='lan-box'),
                             _session('ops', host='gone-box')]}

    def test_each_session_is_rebuilt_on_its_own_host(self):
        results = self.restore(self.snap())

        self.assertEqual([(r['host'], r['session'], r['status']) for r in results], [
            ('local', 'web', 'restored'),
            ('lan-box', 'dev', 'restored'),
            ('gone-box', 'ops', 'failed'),
        ])
        self.assertEqual(results[2]['reason'], 'host_not_configured')
        self.assertIn(('lan-box', 'new-session'), self.hosts_seen)
        self.assertNotIn(('local', 'new-session'),
                         [h for h in self.hosts_seen if h[0] == 'lan-box'])

    def test_missing_remote_cwd_falls_back_to_the_remote_home(self):
        self.restore(self.snap())

        remote_new = [c for (h, _), c in zip(self.hosts_seen, self.capture_calls)
                      if h == 'lan-box' and c[0] == 'new-session'][0]
        self.assertEqual(remote_new[remote_new.index('-c') + 1], '/home/remote')

    def test_unreachable_host_fails_only_its_own_sessions(self):
        self.directory.codes = {'lan-box': 'unreachable'}

        results = self.restore(self.snap())

        self.assertEqual([r['status'] for r in results], ['restored', 'failed', 'failed'])
        self.assertEqual(results[1]['reason'], 'unreachable')
        self.assertNotIn('lan-box', [h for h, _ in self.hosts_seen])

    def test_focus_never_moves_to_another_host(self):
        snap = {'name': 'slot', 'saved_at': NOW,
                'sessions': [_session('dev', attached=True, host='lan-box')]}

        results = self.restore(snap)

        self.assertEqual(results[0]['status'], 'restored')
        self.assertEqual(self.tmux.commands, [])
        self.assertEqual(self.tmux.session, 'scratch')

    def test_same_name_on_another_host_is_not_the_attached_session(self):
        # The control client is on local 'web'; restoring lan-box's 'web'
        # must not do the switch-before-kill dance on the local client.
        self.tmux.session = 'web'
        self.live = 'web\t1\n'
        snap = {'name': 'slot', 'saved_at': NOW,
                'sessions': [_session('web', host='lan-box')]}

        self.restore(snap, mode='replace')

        self.assertFalse(any(c.startswith('switch-client') for c in self.tmux.commands))


class _Client:
    def __init__(self):
        self.queued, self.sent = [], []
        self._closed = False

    def enqueue(self, data):
        self.queued.append(server.json.loads(data))
        return True

    async def send(self, data):
        self.sent.append(server.json.loads(data))


class _SwitchingTmux:
    def __init__(self, ok=True):
        self.host = server.LOCAL_HOST
        self.session = 'web'
        self.subscribers = []
        self.ok = ok
        self.during_switch = None
        self.commands = []
        self.target_gen = 0
        self.inputs = []
        self.panes = []          # what get_initial_state finds in the window

    async def switch_target(self, host, session):
        self.during_switch = list(self.subscribers)
        self.target_gen += 1
        if self.ok:
            self.host, self.session = host, session
        return self.ok

    async def write_input(self, pane, data, *, target_gen=None):
        self.inputs.append((pane, data, target_gen))

    async def send_command(self, cmd):
        self.commands.append(cmd)
        return ''

    async def get_initial_state(self):
        return {'host': self.host.name, 'session': self.session,
                'sessions': [{'name': self.session, 'windows': 1, 'attached': True, 'active': True}],
                'windows': [], 'panes': [{'id': pane} for pane in self.panes],
                'active_pane': '', 'layout': ''}


class SwitchHostTest(unittest.TestCase):
    def setUp(self):
        self.directory = _FakeDirectory()
        self.tmux = _SwitchingTmux()
        self.runs = []
        self.rc = 0

        async def run(*args, host=None):
            self.runs.append((host.name, args))
            return self.rc

        patcher = patch.multiple(
            server,
            HOSTS={'local': server.LOCAL_HOST, 'lan-box': REMOTE},
            DIRECTORY=self.directory,
            tmux=self.tmux,
            _run_tmux=run,
            _refresh_hosts_soon=lambda force=False: None,
            _allowed_sessions={},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def switch(self, client, **kwargs):
        asyncio.run(server._switch_host(client, 'lan-box', 'dev', **kwargs))

    def test_every_subscriber_gets_init_and_nothing_flows_during_the_switch(self):
        me, other = _Client(), _Client()
        self.tmux.subscribers += [me, other]

        self.switch(me)

        self.assertEqual(self.tmux.during_switch, [])
        for client in (me, other):
            self.assertEqual([m['type'] for m in client.queued], ['init'])
            self.assertEqual(client.queued[0]['host'], 'lan-box')
        self.assertEqual(self.tmux.subscribers, [me, other])
        self.assertEqual(server._allowed_sessions['lan-box'], {'dev'})

    def test_preflight_failure_changes_nothing(self):
        self.directory.codes = {'lan-box': 'unreachable'}
        me = _Client()
        self.tmux.subscribers.append(me)

        self.switch(me)

        self.assertIsNone(self.tmux.during_switch)
        self.assertEqual(me.sent, [{'type': 'host_error', 'host': 'lan-box', 'code': 'unreachable'}])
        self.assertEqual(self.tmux.host.name, 'local')

    def test_session_gone_is_reported_before_switching(self):
        self.rc = 1
        me = _Client()

        self.switch(me)

        self.assertEqual(self.runs, [('lan-box', ('has-session', '-t', '=dev'))])
        self.assertEqual(me.sent[0]['code'], 'session_gone')
        self.assertIsNone(self.tmux.during_switch)

    def test_new_session_is_created_on_the_host_first(self):
        me = _Client()

        self.switch(me, create=True)

        self.assertIn(('lan-box', ('new-session', '-d', '-s', 'dev')), self.runs)
        self.assertEqual(self.tmux.host.name, 'lan-box')

    def test_failed_switch_still_resends_the_view_and_reports(self):
        self.tmux.ok = False
        me = _Client()
        self.tmux.subscribers.append(me)

        self.switch(me)

        self.assertEqual(me.queued[0]['type'], 'init')
        self.assertEqual(me.queued[0]['host'], 'local')
        self.assertEqual(me.sent[-1]['code'], 'switch_failed')
        self.assertEqual(self.tmux.subscribers, [me])

    def test_closed_client_is_not_resubscribed(self):
        me, gone = _Client(), _Client()
        gone._closed = True
        self.tmux.subscribers += [me, gone]

        self.switch(me)

        self.assertEqual(self.tmux.subscribers, [me])


class DisconnectHostTest(SwitchHostTest):
    def setUp(self):
        super().setUp()
        self.stopped = []

        async def stop_master(host):
            self.stopped.append(host.name)
        patcher = patch.object(server.tmux_hosts, 'stop_master', stop_master)
        patcher.start()
        self.addCleanup(patcher.stop)

    def disconnect(self, client):
        asyncio.run(server._disconnect_host(client, 'lan-box'))

    def test_other_host_is_closed_without_moving_anyone(self):
        me = _Client()
        self.tmux.subscribers.append(me)

        self.disconnect(me)

        self.assertIsNone(self.tmux.during_switch)
        self.assertEqual(me.queued, [])
        self.assertEqual(self.stopped, ['lan-box'])
        self.assertEqual(self.directory.codes, {'lan-box': 'disconnected'})

    def test_active_host_sends_everyone_back_to_the_local_session_first(self):
        me, other = _Client(), _Client()
        self.tmux.host, self.tmux.session = REMOTE, 'dev'
        self.tmux.subscribers += [me, other]

        self.disconnect(me)

        self.assertEqual(self.tmux.during_switch, [])
        self.assertEqual((self.tmux.host.name, self.tmux.session), ('local', server.SESSION))
        for client in (me, other):
            self.assertEqual([m['type'] for m in client.queued], ['init'])
            self.assertEqual(client.queued[0]['host'], 'local')
        self.assertEqual(self.tmux.subscribers, [me, other])
        self.assertEqual(self.stopped, ['lan-box'])

    def test_failed_move_keeps_the_connection(self):
        self.tmux.ok = False
        self.tmux.host = REMOTE
        me = _Client()

        self.disconnect(me)

        self.assertEqual(me.sent, [{'type': 'host_error', 'host': 'lan-box', 'code': 'switch_failed'}])
        self.assertEqual(self.stopped, [])
        self.assertEqual(self.directory.codes, {})

    def test_connecting_again_lifts_the_disconnect(self):
        self.directory.codes['lan-box'] = 'disconnected'

        async def ensure_master(host, ask=None):
            return self.directory.codes.get(host.name, '')
        with patch.object(server.tmux_hosts, 'ensure_master', ensure_master):
            code = asyncio.run(server._sign_in(_Client(), 'lan-box'))
        self.assertEqual(code, '')

    def test_only_remote_hosts_can_be_disconnected(self):
        with self.assertRaises(server.PolicyViolation):
            server._validated_message(server.json.dumps({'type': 'disconnect_host', 'host': 'local'}))
        server._validated_message(server.json.dumps({'type': 'disconnect_host', 'host': 'lan-box'}))


class UnknownPaneTest(unittest.TestCase):
    """A pane the server hasn't listed yet is looked up, not a violation."""

    def setUp(self):
        self.tmux = _SwitchingTmux()
        patcher = patch.multiple(server, tmux=self.tmux, _allowed_panes={'%0'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def handle(self, **msg):
        msg = server._validated_message(server.json.dumps(msg))
        asyncio.run(server._handle_msg(_Client(), msg))

    def test_a_pane_split_off_a_moment_ago_is_accepted(self):
        self.tmux.panes = ['%0', '%1']
        self.handle(type='input', pane='%1', data='ls\r', gen=0)
        self.assertEqual(self.tmux.inputs, [('%1', b'ls\r', 0)])
        self.assertEqual(server._allowed_panes, {'%0', '%1'})

    def test_a_pane_outside_the_window_is_dropped_without_closing(self):
        self.tmux.panes = ['%0']
        for msg in ({'type': 'input', 'pane': '%7', 'data': 'x', 'gen': 0},
                    {'type': 'get_snapshot', 'pane': '%7'},
                    {'type': 'select_pane', 'pane': '%7'},
                    {'type': 'split_window', 'direction': 'h', 'pane': '%7'}):
            with self.subTest(msg=msg['type']):
                self.handle(**msg)
        self.assertEqual(self.tmux.inputs, [])
        self.assertEqual(self.tmux.commands, [])

    def test_malformed_pane_ids_are_still_violations(self):
        for msg in ({'type': 'input', 'pane': '%1; kill-server', 'data': 'x', 'gen': 0},
                    {'type': 'get_snapshot', 'pane': 'x'},
                    {'type': 'split_window', 'direction': 'h', 'pane': '%%'}):
            with self.subTest(msg=msg['type']):
                with self.assertRaises(server.PolicyViolation):
                    server._validated_message(server.json.dumps(msg))


class ResizeMasterTest(unittest.TestCase):
    """Only someone using a browser makes it the one that sizes the window."""

    def setUp(self):
        self.tmux = _SwitchingTmux()
        patcher = patch.multiple(server, tmux=self.tmux, _allowed_panes={'%0'},
                                 _resize_master=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def type(self, client, data):
        msg = server._validated_message(server.json.dumps(
            {'type': 'input', 'pane': '%0', 'data': data, 'gen': 0}))
        asyncio.run(server._handle_msg(client, msg))

    def test_typing_takes_the_window_size(self):
        client = _Client()
        self.type(client, 'ls\r')
        self.assertIs(server._resize_master, client)

    def test_query_replies_and_focus_reports_do_not(self):
        # What xterm 5.3 sends by itself, which every open browser sends alike.
        replies = ('\x1b[?1;2c', '\x1b[>0;276;0c', '\x1b[0n', '\x1b[12;40R',
                   '\x1b[?2026;2$y', '\x1b[8;24;80t', '\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\',
                   '\x1bP1$r0m\x1b\\', '\x1b[>0;276;0c\x1b[?2026;2$y', '\x1b[I', '\x1b[O')
        for data in replies:
            with self.subTest(data=data):
                self.type(_Client(), data)
                self.assertIsNone(server._resize_master)
        # They still reach the pane: the application asked for them.
        self.assertEqual(len(self.tmux.inputs), len(replies))


class StaleViewTest(unittest.TestCase):
    """Pane ids from a view of the host we've left must not reach the new one."""

    def setUp(self):
        self.tmux = _SwitchingTmux()
        self.tmux.target_gen = 2
        patcher = patch.multiple(server, tmux=self.tmux, _allowed_panes={'%0'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def handle(self, **msg):
        msg = server._validated_message(server.json.dumps(msg))
        asyncio.run(server._handle_msg(_Client(), msg))

    def test_input_from_the_previous_view_is_dropped(self):
        self.handle(type='input', pane='%0', data='rm -rf ~\r', gen=1)
        self.assertEqual(self.tmux.inputs, [])

    def test_input_from_the_current_view_carries_its_generation(self):
        self.handle(type='input', pane='%0', data='ls\r', gen=2)
        self.assertEqual(self.tmux.inputs, [('%0', b'ls\r', 2)])

    def test_input_must_say_which_view_it_came_from(self):
        for gen in (None, '2', True, -1):
            msg = {'type': 'input', 'pane': '%0', 'data': 'x'}
            if gen is not None:
                msg['gen'] = gen
            with self.subTest(gen=gen):
                with self.assertRaises(server.PolicyViolation):
                    server._validated_message(server.json.dumps(msg))

    def test_other_pane_messages_from_the_previous_view_are_dropped(self):
        self.handle(type='split_window', direction='h', pane='%0', gen=1)
        self.handle(type='select_pane', pane='%0', gen=1)
        self.assertEqual(self.tmux.commands, [])
        self.handle(type='select_pane', pane='%0', gen=2)
        self.assertEqual(self.tmux.commands, ['select-pane -t %0'])

    def test_views_carry_the_generation(self):
        state = asyncio.run(self.tmux.get_initial_state())
        with patch.object(server, 'DIRECTORY', _FakeDirectory()):
            msg = server.json.loads(server._view_message('init', state))
        self.assertEqual(msg['gen'], 2)


class HostMessageValidationTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.multiple(
            server,
            HOSTS={'local': server.LOCAL_HOST, 'lan-box': REMOTE},
            tmux=_SwitchingTmux(),
            _allowed_sessions={'local': {'web'}, 'lan-box': {'dev'}},
            _allowed_windows={'@4'},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def valid(self, **msg):
        return server._validated_message(server.json.dumps(msg))

    def test_session_must_exist_on_the_named_host(self):
        self.valid(type='select_session', session='dev', host='lan-box')
        self.valid(type='select_session', session='web')
        with self.assertRaises(server.PolicyViolation):
            self.valid(type='select_session', session='web', host='lan-box')
        with self.assertRaises(server.PolicyViolation):
            self.valid(type='kill_session', session='dev')

    def test_unknown_host_is_rejected(self):
        for host in ('elsewhere', 42, '', '-oProxyCommand=x'):
            with self.subTest(host=host):
                with self.assertRaises(server.PolicyViolation):
                    self.valid(type='new_session', host=host)

    def test_window_id_requires_the_view_and_accepts_a_stale_id(self):
        self.valid(type='kill_window', window='@7', host='lan-box', gen=0)
        for fields in ({'window': '@4'}, {'window': '@4', 'host': 'local'},
                       {'window': '@x', 'host': 'local', 'gen': 0}):
            with self.subTest(fields=fields), self.assertRaises(server.PolicyViolation):
                self.valid(type='kill_window', **fields)

    def test_window_handler_ignores_stale_views_and_cached_client_indices(self):
        server.tmux.session = 'another-session'
        run = AsyncMock(return_value=0)
        with patch.object(server, '_run_tmux', run):
            for host, window, gen in (('lan-box', '@4', 0), ('local', '@4', 1),
                                      ('local', '@7', 0), ('local', 0, 0)):
                msg = self.valid(type='kill_window', host=host, window=window, gen=gen)
                asyncio.run(server._handle_msg(_Client(), msg))
        run.assert_not_awaited()

    def test_window_mutations_target_the_window_id(self):
        server.tmux.session = 'another-session'
        run = AsyncMock(return_value=0)
        with patch.multiple(server, _run_tmux=run, _send_current_view=AsyncMock()):
            for action, command, extra, args in (
                ('rename_window', 'rename-window', {'name': 'new'}, ('new',)),
                ('kill_window', 'kill-window', {}, ()),
            ):
                msg = self.valid(type=action, host='local', window='@4', gen=0, **extra)
                asyncio.run(server._handle_msg(_Client(), msg))
                run.assert_awaited_with(command, '-t', '@4', *args)

    def test_window_selection_keeps_its_window_id_and_generation(self):
        client = _Client()
        command = AsyncMock(side_effect=['', '1|2|%9', ''])
        msg = self.valid(type='select_window', host='local', window='@4', gen=0)
        with patch.object(server.tmux, 'send_command', command), patch.multiple(
            server, _resize_master=None, _send_current_view=AsyncMock(),
        ):
            asyncio.run(server._handle_msg(client, msg))
        self.assertEqual([call.args[0] for call in command.await_args_list], [
            'select-window -t @4',
            'display-message -p -t @4 "#{window_zoomed_flag}|#{window_panes}|#{pane_id}"',
            'resize-pane -Z -t %9',
        ])
        self.assertTrue(all(call.kwargs == {'target_gen': 0} for call in command.await_args_list))

    def test_failed_session_rename_keeps_the_current_session(self):
        client = _Client()
        run = AsyncMock(return_value=1)
        state, view = AsyncMock(), AsyncMock()
        msg = self.valid(type='rename_session', host='local', session='web', name='taken')
        with patch.multiple(server, _run_tmux=run, _send_state=state, _send_current_view=view):
            asyncio.run(server._handle_msg(client, msg))
        run.assert_awaited_once_with('rename-session', '-t', '=web', 'taken', host=server.LOCAL_HOST)
        self.assertEqual(server.tmux.session, 'web')
        state.assert_awaited_once_with(client)
        view.assert_not_awaited()
        self.assertEqual(client.sent, [{'type': 'host_error', 'host': 'local', 'code': 'rename_failed'}])

    def test_successful_session_rename_updates_the_current_view(self):
        client = _Client()
        view = AsyncMock()
        command = AsyncMock(return_value='new_name')
        msg = self.valid(type='rename_session', session='web', name='new.name')
        with patch.object(server.tmux, 'send_command', command), patch.multiple(
            server, _run_tmux=AsyncMock(return_value=0), _send_current_view=view,
        ):
            asyncio.run(server._handle_msg(client, msg))
        self.assertEqual(server.tmux.session, 'new_name')
        command.assert_awaited_once_with('display-message -p "#{session_name}"', target_gen=0)
        view.assert_awaited_once_with(client)


class SignInTest(unittest.TestCase):
    """A host that wants a password: prompts go to the browser that asked,
    and the switch it was trying to make carries on afterwards."""

    def setUp(self):
        self.directory = _FakeDirectory({'lan-box': 'auth_required'})
        self.tmux = _SwitchingTmux()
        self.master_calls = []
        self.password = 's3cret'

        async def ensure_master(host, ask=None):
            self.master_calls.append(host.name)
            for _ in range(3):
                answer = await ask("me@lan-box's password: ")
                if answer == self.password:
                    self.directory.codes = {}
                    return ''
            return 'auth_required'

        async def run(*args, host=None):
            return 0

        patcher = patch.multiple(
            server,
            HOSTS={'local': server.LOCAL_HOST, 'lan-box': REMOTE},
            DIRECTORY=self.directory,
            tmux=self.tmux,
            _run_tmux=run,
            _refresh_hosts_soon=lambda force=False: None,
            _allowed_sessions={},
            _auth_prompts={},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(server.tmux_hosts, 'ensure_master', ensure_master)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def answer_prompts(self, client, answers):
        """Plays the browser: answers each prompt as it shows up."""
        for answer in answers:
            while not any(m['type'] == 'host_auth_prompt' for m in client.sent):
                await asyncio.sleep(0.001)
            prompt = next(m for m in client.sent if m['type'] == 'host_auth_prompt')
            client.sent.remove(prompt)
            msg = {'type': 'host_auth_answer', 'id': prompt['id']}
            msg.update(answer)
            await server._handle_msg(client, server._validated_message(server.json.dumps(msg)))

    def test_switch_signs_in_then_switches(self):
        me = _Client()
        self.tmux.subscribers.append(me)

        async def scenario():
            await server._switch_host(me, 'lan-box', 'dev')
            await self.answer_prompts(me, [{'answer': 'wrong'}, {'answer': 's3cret'}])
            for _ in range(100):
                if self.tmux.host.name == 'lan-box':
                    break
                await asyncio.sleep(0.005)
        asyncio.run(scenario())

        self.assertEqual(self.tmux.host.name, 'lan-box')
        self.assertEqual(me.queued[-1]['type'], 'init')
        self.assertEqual(server._auth_prompts, {})

    def test_cancel_stops_asking_and_reports(self):
        me = _Client()

        async def scenario():
            server._start_sign_in(me, 'lan-box')
            await self.answer_prompts(me, [{'cancel': True}])
            for _ in range(100):
                if any(m['type'] == 'host_error' for m in me.sent):
                    break
                await asyncio.sleep(0.005)
        asyncio.run(scenario())

        # ensure_master asked three times; only the first reached the browser.
        self.assertEqual([m['type'] for m in me.sent], ['host_error'])
        self.assertEqual(me.sent[0]['code'], 'auth_cancelled')
        self.assertEqual(self.tmux.host.name, 'local')

    def test_only_the_asked_client_can_answer(self):
        me, other = _Client(), _Client()

        async def scenario():
            server._start_sign_in(me, 'lan-box')
            while not me.sent:
                await asyncio.sleep(0.001)
            prompt_id = me.sent[0]['id']
            await server._handle_msg(other, {'type': 'host_auth_answer', 'id': prompt_id,
                                             'answer': 's3cret'})
            return server._auth_prompts[prompt_id][1].done()
        self.assertFalse(asyncio.run(scenario()))

    def test_answer_validation(self):
        ok = {'type': 'host_auth_answer', 'id': 'abc_DEF-123', 'answer': 'pässwörd !"#$'}
        server._validated_message(server.json.dumps(ok))
        server._validated_message(server.json.dumps({'type': 'host_auth_answer', 'id': 'a',
                                                     'cancel': True}))
        for bad in ({'answer': 'a\nb'}, {'answer': 'x' * 1025}, {'answer': 42},
                    {'id': '../x'}, {'id': ''}, {'cancel': 'yes'}):
            with self.subTest(bad=bad):
                with self.assertRaises(server.PolicyViolation):
                    server._validated_message(server.json.dumps({**ok, **bad}))
        with self.assertRaises(server.PolicyViolation):
            server._validated_message(server.json.dumps({'type': 'connect_host', 'host': 'local'}))
        server._validated_message(server.json.dumps({'type': 'connect_host', 'host': 'lan-box'}))


class SaveSkipsUnreachableHostTest(unittest.TestCase):
    def test_unreachable_host_is_named_not_fatal(self):
        async def capture(*args, host=None):
            if args[0] == 'list-sessions':
                return 0, 'web\t1\n'
            if args[0] == 'list-windows':
                return 0, '0\t' + LAYOUT_SOLO + '\t1\t80\t24\tw\n'
            return 0, '0\t%1\t0\t1\t/\n'

        with patch.multiple(server,
                            HOSTS={'local': server.LOCAL_HOST, 'lan-box': REMOTE},
                            DIRECTORY=_FakeDirectory({'lan-box': 'unreachable'}),
                            _run_tmux_capture=capture):
            snap, code, skipped = asyncio.run(server._capture_all_sessions('slot'))
        self.assertEqual(code, '')
        self.assertEqual(skipped, ['lan-box'])
        self.assertEqual([(s['host'], s['session']) for s in snap['sessions']], [('local', 'web')])


class _FakeTmuxControl:
    def __init__(self):
        # Deliberately not a name SNAP restores, so tests don't get a
        # switch-client dance by accident — only tests that opt in (by
        # setting self.tmux.session to a colliding name) exercise that path.
        self.session = 'scratch'
        self.host = server.LOCAL_HOST
        self.subscribers = []
        self.commands = []

    async def send_command(self, cmd):
        self.commands.append(cmd)
        return ''


async def _noop(*args, **kwargs):
    return None


class SnapshotDeliveryTest(unittest.TestCase):
    def test_snapshot_is_queued_with_broadcasts_not_sent_directly(self):
        class Client:
            def __init__(self):
                self.queued, self.sent = [], []

            def enqueue(self, data):
                self.queued.append(data)
                return True

            async def send(self, data):
                self.sent.append(data)

        async def fake_snapshot(pane, deliver):
            deliver({
                'data': b'row', 'cursor_x': 1, 'cursor_y': 2,
                'pane_cols': 80, 'pane_rows': 24, 'alternate_on': 0,
                'scroll_region_upper': 0, 'scroll_region_lower': 23,
            })

        client = Client()
        tmux = type('Tmux', (), {'snapshot_pane': staticmethod(fake_snapshot)})()
        with patch.multiple(server, tmux=tmux, _allowed_panes={'%3'}):
            asyncio.run(server._handle_msg(client, {'type': 'get_snapshot', 'pane': '%3'}))
        self.assertEqual(client.sent, [])
        self.assertEqual(len(client.queued), 1)
        msg = server.json.loads(client.queued[0])
        self.assertEqual(msg['type'], 'snapshot')
        self.assertEqual(msg['pane'], '%3')
        self.assertEqual(msg['data'], 'cm93')   # base64 of b'row'
        self.assertEqual(msg['scroll_region_lower'], 23)


class FileViewerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = os.path.join(self.tmp, "a dir with 'quote'")
        os.makedirs(os.path.join(self.dir, 'sub'))
        with open(os.path.join(self.dir, 'README.md'), 'w') as fh:
            fh.write('# 見出し\n')
        for name in ('.hidden', '-dash', 'with $(id) `x`'):
            open(os.path.join(self.dir, name), 'w').close()
        with open(os.path.join(self.dir, 'bin'), 'wb') as fh:
            fh.write(b'\x7fELF\0\0\1')
        os.symlink('sub', os.path.join(self.dir, 'link'))
        os.symlink('nowhere', os.path.join(self.dir, 'broken'))
        os.mkfifo(os.path.join(self.dir, 'fifo'))
        self.tmux = _SwitchingTmux()
        self.tmux.panes = ['%3']
        self.cwd = self.dir
        self.captures = []

        async def capture(*args, host=None):
            self.captures.append(args)
            return 0, self.cwd + '\n'

        patcher = patch.multiple(
            server,
            HOSTS={'local': server.LOCAL_HOST, 'lan-box': REMOTE},
            tmux=self.tmux,
            _run_tmux_capture=capture,
            _allowed_panes={'%3'},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, **msg):
        client = _Client()
        msg.setdefault('host', 'local')
        asyncio.run(server._answer_file_request(client, msg))
        self.assertEqual(len(client.sent), 1)
        return client.sent[0]

    def test_lists_a_directory_with_awkward_names(self):
        reply = self.ask(type='list_dir', id=4, path=self.dir)
        self.assertEqual(reply['type'], 'dir_listing')
        self.assertEqual(reply['id'], 4)
        self.assertEqual(reply['path'], self.dir)
        self.assertFalse(reply['truncated'])
        kinds = {e['name']: (e['kind'], e['link']) for e in reply['entries']}
        self.assertEqual(kinds, {
            'README.md': ('f', False), '.hidden': ('f', False), '-dash': ('f', False),
            'with $(id) `x`': ('f', False), 'bin': ('f', False), 'sub': ('d', False),
            'link': ('d', True), 'broken': ('o', True), 'fifo': ('o', False),
        })

    def test_dot_dot_comes_back_resolved(self):
        reply = self.ask(type='list_dir', path=os.path.join(self.dir, 'sub', '..'))
        self.assertEqual(reply['path'], self.dir)

    def test_starts_from_the_pane_cwd(self):
        reply = self.ask(type='list_dir', pane='%3', gen=0)
        self.assertEqual(reply['path'], self.dir)
        self.assertEqual(self.captures,
                         [('display-message', '-p', '-t', '%3', '#{pane_current_path}')])

    def test_falls_back_to_home_without_a_usable_cwd(self):
        home = os.path.realpath(os.path.expanduser('~'))
        self.assertEqual(self.ask(type='list_dir')['path'], home)
        self.assertEqual(self.ask(type='list_dir', pane='%9')['path'], home)   # not in this window
        self.cwd = 'relative'
        self.assertEqual(self.ask(type='list_dir', pane='%3')['path'], home)

    def test_cut_at_max_entries(self):
        many = os.path.join(self.tmp, 'many')
        os.mkdir(many)
        for i in range(server.MAX_DIR_ENTRIES + 5):
            open(os.path.join(many, f'f{i}'), 'w').close()
        reply = self.ask(type='list_dir', path=many)
        self.assertTrue(reply['truncated'])
        self.assertEqual(len(reply['entries']), server.MAX_DIR_ENTRIES)

    def test_reads_a_text_file(self):
        path = os.path.join(self.dir, 'README.md')
        reply = self.ask(type='read_file', id=9, path=path)
        self.assertEqual(reply['type'], 'file_content')
        self.assertEqual(reply['id'], 9)
        self.assertEqual(reply['path'], path)
        self.assertEqual(base64.b64decode(reply['data']).decode('utf-8'), '# 見出し\n')
        self.assertEqual(reply['size'], len('# 見出し\n'.encode('utf-8')))
        self.assertFalse(reply['truncated'])
        self.assertFalse(reply['binary'])

    def test_parent_after_symlink_is_resolved_by_the_host(self):
        target = os.path.join(self.tmp, 'target')
        os.makedirs(os.path.join(target, 'child'))
        os.symlink(os.path.join(target, 'child'), os.path.join(self.dir, 'alias'))
        with open(os.path.join(target, 'README.md'), 'wb') as fh:
            fh.write(b'from symlink target')
        path = os.path.join(self.dir, 'alias', '..', 'README.md')
        reply = self.ask(type='read_file', path=path)
        self.assertEqual(reply['type'], 'file_content')
        self.assertEqual(base64.b64decode(reply['data']), b'from symlink target')
        reply = self.ask(type='list_dir', path=os.path.dirname(path))
        self.assertEqual(reply['type'], 'dir_listing')
        self.assertEqual(reply['path'], target)
        self.assertEqual({entry['name'] for entry in reply['entries']}, {'child', 'README.md'})

    def test_binary_file_is_flagged_not_sent(self):
        reply = self.ask(type='read_file', path=os.path.join(self.dir, 'bin'))
        self.assertTrue(reply['binary'])
        self.assertEqual(reply['data'], '')

    def test_large_file_is_cut_and_bytes_survive(self):
        path = os.path.join(self.tmp, 'big.txt')
        body = bytes(range(1, 256)) * (server.FILE_READ_LIMIT // 255 + 10)
        with open(path, 'wb') as fh:
            fh.write(body)
        reply = self.ask(type='read_file', path=path)
        self.assertTrue(reply['truncated'])
        self.assertEqual(reply['size'], len(body))
        self.assertEqual(base64.b64decode(reply['data']), body[:server.FILE_READ_LIMIT])

    def test_errors_are_fixed_codes(self):
        cases = (
            ({'type': 'read_file', 'path': os.path.join(self.dir, 'fifo')}, 'not_regular'),
            ({'type': 'read_file', 'path': os.path.join(self.dir, 'sub')}, 'is_directory'),
            ({'type': 'read_file', 'path': os.path.join(self.dir, 'gone')}, 'not_found'),
            ({'type': 'read_file', 'path': os.path.join(self.dir, 'broken')}, 'not_found'),
            ({'type': 'list_dir', 'path': os.path.join(self.dir, 'README.md')}, 'not_a_directory'),
            ({'type': 'list_dir', 'path': os.path.join(self.dir, 'gone')}, 'not_found'),
            ({'type': 'read_file', 'path': 'README.md'}, 'invalid_path'),
            ({'type': 'read_file', 'path': self.dir + '/a\nb'}, 'invalid_path'),
            ({'type': 'read_file', 'path': '/\udcff'}, 'invalid_path'),
            ({'type': 'list_dir', 'path': '/' + 'x' * server.MAX_FILE_PATH_BYTES}, 'invalid_path'),
        )
        for msg, code in cases:
            with self.subTest(msg=msg):
                reply = self.ask(id=1, **msg)
                self.assertEqual(reply['type'], 'file_error')
                self.assertEqual(reply['code'], code)
                self.assertEqual(reply['request'], msg['type'])
                self.assertEqual(reply['path'], msg['path'])

    @unittest.skipIf(os.geteuid() == 0, 'root reads everything')
    def test_unreadable_is_permission_denied(self):
        secret = os.path.join(self.tmp, 'secret')
        os.mkdir(secret)
        with open(os.path.join(secret, 'f'), 'w') as fh:
            fh.write('x')
        os.chmod(os.path.join(secret, 'f'), 0)
        self.assertEqual(self.ask(type='read_file', path=os.path.join(secret, 'f'))['code'],
                         'permission_denied')
        os.chmod(secret, 0)
        self.addCleanup(os.chmod, secret, 0o700)
        self.assertEqual(self.ask(type='list_dir', path=secret)['code'], 'permission_denied')

    def test_only_the_viewed_host(self):
        reply = self.ask(type='list_dir', host='lan-box', path='/')
        self.assertEqual(reply['code'], 'host_changed')
        reply = self.ask(type='list_dir', pane='%3', gen=self.tmux.target_gen + 1)
        self.assertEqual(reply['code'], 'host_changed')
        self.assertEqual(self.captures, [])

    def write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, 'wb') as fh:
            fh.write(data)
        return path

    def test_reads_an_image_whole_with_its_type(self):
        png = b'\x89PNG\r\n\x1a\n' + bytes(range(256)) * 4
        path = self.write('pic.png', png)
        reply = self.ask(type='read_file', id=5, path=path, image=True)
        self.assertEqual(reply['type'], 'file_content')
        self.assertEqual(reply['mime'], 'image/png')
        self.assertEqual(reply['size'], len(png))
        self.assertFalse(reply['truncated'])
        self.assertEqual(base64.b64decode(reply['data']), png)

    def test_image_types_come_from_the_content(self):
        cases = {
            b'\xff\xd8\xff\xe0\0\x10JFIF': 'image/jpeg',
            b'GIF89a\1\0\1\0': 'image/gif',
            b'RIFF\x24\0\0\0WEBPVP8 ': 'image/webp',
            b'\0\0\0\x1cftypavif\0\0\0\0avifmif1': 'image/avif',
            b'\0\0\0\x1cftypmif1\0\0\0\0mif1avif': 'image/avif',
            b'BM\x36\0\0\0\0\0\0\0\x36\0\0\0\x28\0\0\0': 'image/bmp',
            b'\0\0\1\0\1\0\x10\x10': 'image/x-icon',
            b'<svg xmlns="http://www.w3.org/2000/svg"/>': 'image/svg+xml',
            b'\xef\xbb\xbf<?xml version="1.0"?>\n<!-- by hand -->\n'
            b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "x.dtd">\n<svg>': 'image/svg+xml',
            b'\0\0\0\x18ftypheic\0\0\0\0mif1heic': '',   # HEIC: few browsers draw it
            b'BMW notes, not a bitmap': '',
            b'<svgfoo/>': '',
            b'<html><svg></svg></html>': '',
            b'plain text': '',
        }
        for data, mime in cases.items():
            with self.subTest(data=data):
                self.assertEqual(server._image_type(data), mime)

    def test_not_an_image_is_unsupported(self):
        path = self.write('fake.png', b'just text\n')
        reply = self.ask(type='read_file', path=path, image=True)
        self.assertEqual((reply['type'], reply['code']), ('file_error', 'unsupported_image'))

    def test_image_over_the_limit_is_refused_with_its_size(self):
        size = server.IMAGE_READ_LIMIT + 1
        path = self.write('huge.png', b'\x89PNG\r\n\x1a\n' + b'\0' * (size - 8))
        reply = self.ask(type='read_file', path=path, image=True)
        self.assertEqual(reply['code'], 'too_large')
        self.assertEqual(reply['size'], size)
        self.assertNotIn('data', reply)

    def test_image_at_the_limit_is_read(self):
        size = server.IMAGE_READ_LIMIT
        path = self.write('edge.png', b'\x89PNG\r\n\x1a\n' + b'\0' * (size - 8))
        reply = self.ask(type='read_file', path=path, image=True)
        self.assertEqual(reply['type'], 'file_content')
        self.assertEqual(len(base64.b64decode(reply['data'])), size)

    def test_image_reads_get_their_own_limit_and_timeout(self):
        calls = []

        async def run_shell(host, script, stdin, **kwargs):
            calls.append((script, kwargs))
            return 10, '', ''

        with patch.object(server.tmux_hosts, 'run_shell', run_shell):
            self.ask(type='read_file', path='/a.png', image=True)
            self.ask(type='read_file', path='/a.txt')
        (image_script, image_kw), (text_script, text_kw) = calls
        self.assertIs(image_script, server._READ_IMAGE)
        self.assertEqual(image_kw, {'limit': server.IMAGE_READ_LIMIT + 32,
                                    'timeout': server.IMAGE_READ_TIMEOUT})
        self.assertIs(text_script, server._READ_FILE)
        self.assertEqual(text_kw, {})

    def test_image_errors_match_text_ones(self):
        self.assertEqual(self.ask(type='read_file', path=os.path.join(self.dir, 'fifo'),
                                  image=True)['code'], 'not_regular')
        self.assertEqual(self.ask(type='read_file', path=os.path.join(self.dir, 'sub'),
                                  image=True)['code'], 'is_directory')
        self.assertEqual(self.ask(type='read_file', path=os.path.join(self.dir, 'gone.png'),
                                  image=True)['code'], 'not_found')

    def test_one_request_at_a_time_and_only_the_latest_waits(self):
        answered = []
        release = None

        async def answer(client, msg):
            answered.append(msg['id'])
            if msg['id'] == 1:
                await release.wait()

        async def scenario():
            nonlocal release
            release = asyncio.Event()
            client = _Client()
            with patch.object(server, '_answer_file_request', answer):
                task = server._queue_file_request(client, {'id': 1})
                await asyncio.sleep(0)
                self.assertIsNone(server._queue_file_request(client, {'id': 2}))
                self.assertIsNone(server._queue_file_request(client, {'id': 3}))
                release.set()
                await task
            self.assertNotIn(client, server._file_requests)
        asyncio.run(scenario())
        self.assertEqual(answered, [1, 3])

    def test_handle_msg_answers_off_the_message_loop(self):
        async def scenario():
            client = _Client()
            await server._handle_msg(client, {'type': 'list_dir', 'id': 2, 'host': 'local',
                                              'path': self.dir})
            self.assertEqual(client.sent, [])   # not answered inline
            while client in server._file_requests:
                await asyncio.sleep(0.01)
            return client
        client = asyncio.run(scenario())
        self.assertEqual([m['type'] for m in client.sent], ['dir_listing'])


class _AgentTmux:
    """Answers list-panes and capture-pane like a control client would:
    UTF-8 bytes read as latin-1."""
    def __init__(self, panes, screens):
        self.host = server.LOCAL_HOST
        self.target_gen = 0
        self.panes, self.screens = panes, screens
        self.captured = []
        self.move_during_capture = False
        self.view = 'web|1|0|%9'   # the browsers show web:1

    @staticmethod
    def _wire(text):
        return text.encode('utf-8').decode('latin-1')

    async def send_command(self, cmd, *, target_gen=None):
        assert cmd.startswith('list-panes -a ')
        return self._wire('\n'.join(self.panes))

    async def send_command_list(self, cmds, on_end=None, *, target_gen=None):
        if self.move_during_capture:
            self.target_gen += 1
        assert cmds[0].startswith('display-message -p ')
        panes = [cmd.rsplit(' ', 1)[1] for cmd in cmds[1:]]
        self.captured.append(panes)
        return [self._wire(self.view)] + [self._wire(self.screens[pane]) for pane in panes]


class AgentStatusPollTest(unittest.TestCase):
    THINKING = '✶ Quantumizing…\n' + '─' * 40 + '\n❯ \n' + '─' * 40 + '\n  ⏸ manual mode on\n'

    def setUp(self):
        self.tmux = _AgentTmux(
            ['5|web|0|%8|claude|✳ Claude Code', '5|web|1|%9|bash|host', '5|ops|0|%3|node|x'],
            {'%8': self.THINKING, '%3': '$ npm test\n'})
        patcher = patch.multiple(server, tmux=self.tmux, _agent_hosts={}, _agent_status_msg=None,
                                 _clients={_Client()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def poll(self):
        if not asyncio.run(server._poll_agent_status()):
            return None
        return server.json.loads(server._agent_status_message())

    def test_only_candidates_are_captured_and_only_agents_reported(self):
        msg = self.poll()
        self.assertEqual(self.tmux.captured, [['%8', '%3']])
        self.assertEqual(msg, {'type': 'agent_status', 'panes': [
            {'host': 'local', 'pane': '%8', 'session': 'web', 'window': 0,
             'agent': 'claude', 'state': 'thinking'},
        ]})

    def test_a_turn_ending_off_screen_is_done_until_its_window_is_shown(self):
        def states():
            return [e['state'] for e in self.poll()['panes']]

        self.assertEqual(states(), ['thinking'])
        self.tmux.screens['%8'] = self.THINKING.replace('✶ Quantumizing…', '✻ Baked for 4s')
        self.assertEqual(states(), ['done'])
        with patch.object(server, '_clients', set()):
            self.tmux.view = 'web|0|0|%8'
            self.assertEqual(states(), ['done'])   # on screen, but no browser
        self.assertEqual(states(), ['done'])       # shown: still done
        self.tmux.view = 'web|1|0|%9'
        self.assertEqual(states(), ['idle'])       # and left

    def test_a_turn_ending_on_screen_is_done_until_a_key_is_typed(self):
        self.tmux.view = 'web|0|0|%8'
        self.poll()
        self.tmux.screens['%8'] = self.THINKING.replace('✶ Quantumizing…', '✻ Baked for 4s')
        self.assertEqual([e['state'] for e in self.poll()['panes']], ['done'])
        client = _Client()
        server._clients = {client}
        server._send_agent_status()
        stale = patch.object(server, '_stale_view', lambda msg: False)
        known = patch.object(server, '_known_pane', AsyncMock(return_value=True))
        with stale, known, patch.object(self.tmux, 'write_input', AsyncMock(), create=True):
            for data in ('\x1b[<64;10;5M', '\x1b[<0;3;4M\x1b[<0;3;4m', '\x1b[I', '\x1b[0n'):
                self.handle(type='input', pane='%8', data=data, gen=0)
            self.assertEqual([m['panes'][0]['state'] for m in client.queued], ['done'])
            self.handle(type='input', pane='%8', data='y', gen=0)
        self.assertEqual([m['panes'][0]['state'] for m in client.queued], ['done', 'idle'])
        self.assertEqual([e['state'] for e in self.poll()['panes']], ['idle'])

    def handle(self, **msg):
        msg = server._validated_message(server.json.dumps(msg))
        asyncio.run(server._handle_msg(_Client(), msg))

    def test_a_poll_across_a_host_switch_is_dropped(self):
        self.tmux.move_during_capture = True
        self.assertIsNone(self.poll())
        self.assertNotIn('local', server._agent_hosts)

    def _run_loop(self, loop, ticks):
        async def run():
            calls = 0

            async def fake_sleep(_):
                nonlocal calls
                calls += 1
                if calls > ticks:
                    raise asyncio.CancelledError

            with patch.object(server.asyncio, 'sleep', fake_sleep):
                with self.assertRaises(asyncio.CancelledError):
                    await loop()

        asyncio.run(run())

    def test_the_loop_sends_only_changes(self):
        client = _Client()
        states = iter(['thinking', 'thinking', 'idle'])

        async def fake_poll():
            server._agent_host('local').entries = [{'pane': '%8', 'state': next(states)}]
            return True

        self.tmux._alive = lambda: True
        with patch.multiple(server, _clients={client}, _poll_agent_status=fake_poll):
            self._run_loop(server._agent_status_loop, 3)
        self.assertEqual([m['panes'][0]['state'] for m in client.queued], ['thinking', 'idle'])

    def test_the_loop_polls_with_no_browser_connected(self):
        self.tmux._alive = lambda: True
        polled = 0

        async def fake_poll():
            nonlocal polled
            polled += 1
            server._agent_host('local').entries = [{'pane': '%8', 'state': 'thinking'}]
            return True

        with patch.multiple(server, _clients=set(), _poll_agent_status=fake_poll):
            self._run_loop(server._agent_status_loop, 2)
            self.assertIn('thinking', server._agent_status_msg)
        self.assertEqual(polled, 2)

    def test_the_loop_leaves_a_dead_control_client_alone(self):
        self.tmux._alive = lambda: False

        async def fail():
            raise AssertionError('polled a dead client')

        with patch.multiple(server, _clients={_Client()}, _poll_agent_status=fail):
            self._run_loop(server._agent_status_loop, 2)


class _AgentDirectory:
    def __init__(self, **reachable):
        self.status = {name: tmux_hosts.HostStatus(reachable=ok) for name, ok in reachable.items()}


class RemoteAgentStatusTest(unittest.TestCase):
    """Hosts the control client is not on, looked at over their own tmux."""
    THINKING = AgentStatusPollTest.THINKING
    BOX = tmux_hosts.TmuxHost('box')

    def setUp(self):
        self.tmux = _AgentTmux([], {})
        self.calls = []
        self.panes = ['9|dev|0|%2|claude|t', '9|dev|1|%5|bash|t']
        self.screens = {'%2': self.THINKING}
        patcher = patch.multiple(
            server, tmux=self.tmux, _agent_hosts={}, _agent_status_msg=None,
            _agent_remote_polls={}, _clients={_Client()},
            HOSTS={'local': server.LOCAL_HOST, 'box': self.BOX},
            DIRECTORY=_AgentDirectory(local=True, box=True))
        patcher.start()
        self.addCleanup(patcher.stop)
        run_patcher = patch.object(server.tmux_hosts, 'run', self.fake_run)
        run_patcher.start()
        self.addCleanup(run_patcher.stop)

    async def fake_run(self, host, *args, timeout=None, limit=None):
        self.calls.append((host.name, args, limit))
        if 'list-panes' in args:
            return 0, '\n'.join(self.panes) + '\n', ''
        marker = args[args.index('display-message') + 2]
        panes = [args[i + 1] for i, a in enumerate(args) if a == '-t']
        return 0, ''.join(self.screens[p] + marker + '\n' for p in panes), ''

    def message(self):
        return server.json.loads(server._agent_status_message())

    def test_a_remote_host_is_read_in_two_calls_with_a_fresh_marker(self):
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.assertEqual(self.message()['panes'], [
            {'host': 'box', 'pane': '%2', 'session': 'dev', 'window': 0,
             'agent': 'claude', 'state': 'thinking'},
        ])
        (_, listing, _), (_, capture, limit) = self.calls
        self.assertEqual(listing[:3], ('-u', 'list-panes', '-a'))
        self.assertEqual(capture[:5], ('-u', 'capture-pane', '-p', '-t', '%2'))
        self.assertEqual(limit, server.AGENT_CAPTURE_LIMIT)
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.assertNotEqual(capture[-1], self.calls[-1][1][-1])

    def test_a_failed_capture_keeps_the_last_look(self):
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.panes.append('9|dev|2|%7|node|t')   # gone before its capture
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.assertEqual([e['pane'] for e in self.message()['panes']], ['%2'])

    def test_a_turn_ending_on_another_host_is_done(self):
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.screens['%2'] = self.THINKING.replace('✶ Quantumizing…', '✻ Baked for 4s')
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.assertEqual([e['state'] for e in self.message()['panes']], ['done'])

    def test_a_look_is_dropped_once_the_control_client_is_on_that_host(self):
        self.tmux.host = self.BOX
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.assertEqual(self.message()['panes'], [])

    def test_a_look_older_than_the_control_clients_is_dropped(self):
        async def scenario():
            task = asyncio.ensure_future(server._poll_remote_agents(self.BOX))
            await asyncio.sleep(0)
            server._agent_host('box').update([], {}, set(), 123.0)
            await task

        asyncio.run(scenario())
        self.assertEqual(server._agent_hosts['box'].checked_at, 123.0)

    def test_another_hosts_agents_go_when_it_is_unreachable_or_stale(self):
        asyncio.run(server._poll_remote_agents(self.BOX))
        self.assertEqual(len(self.message()['panes']), 1)
        server.DIRECTORY.status['box'].reachable = False
        self.assertEqual(self.message()['panes'], [])
        server.DIRECTORY.status['box'].reachable = True
        server._agent_hosts['box'].checked_at -= server.AGENT_REMOTE_STALE + 1
        self.assertEqual(self.message()['panes'], [])

    def test_the_active_hosts_agents_never_go_stale(self):
        agents = server._agent_host('local')
        agents.entries, agents.checked_at = [{'pane': '%1', 'state': 'idle'}], 0.0
        self.assertEqual([e['host'] for e in self.message()['panes']], ['local'])

    def _run_remote_loop(self):
        async def run():
            calls = 0

            async def fake_sleep(_):
                nonlocal calls
                calls += 1
                if calls > 1:
                    raise asyncio.CancelledError

            with patch.object(server.asyncio, 'sleep', fake_sleep):
                with self.assertRaises(asyncio.CancelledError):
                    await server._agent_remote_loop()
                for task in list(server._agent_remote_polls.values()):
                    await task

        asyncio.run(run())

    def test_the_remote_loop_looks_at_reachable_hosts_but_the_active_one(self):
        self._run_remote_loop()
        self.assertEqual({name for name, _, _ in self.calls}, {'box'})

    def test_the_remote_loop_skips_unreachable_hosts_and_idle_servers(self):
        server.DIRECTORY.status['box'].reachable = False
        self._run_remote_loop()
        with patch.object(server, '_clients', set()):
            server.DIRECTORY.status['box'].reachable = True
            self._run_remote_loop()
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()

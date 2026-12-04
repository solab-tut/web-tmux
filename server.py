#!/usr/bin/env python3
from __future__ import annotations

"""
web-tmux control mode server

  127.0.0.1:8766  — static files, and terminal events over a WebSocket on /ws
"""
import asyncio
import base64
import contextlib
import json
import logging
import mimetypes
import os
import re
import secrets
import signal
import time
from datetime import datetime
from email.utils import formatdate
from http import HTTPStatus
from urllib.parse import unquote, urlsplit

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

import agent_status
import askpass
import layout_store
import tmux_hosts
from layout_parser import parse_layout
from layout_store import Ref
from tmux_control import SNAPSHOT_SCROLLBACK_LINES, TmuxControl
from tmux_hosts import LOCAL, LOCAL_HOST, TmuxHost
from web_security import AccessController

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
)
log = logging.getLogger(__name__)
# websockets logs every plain HTTP answer as a rejected handshake; the static
# files and the cookie are logged below instead.
logging.getLogger('websockets.server').setLevel(logging.WARNING)


class _OneLineHandshakeFailure(logging.Filter):
    """Keep malformed HTTP or WebSocket handshakes on one log line."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.getMessage() == 'opening handshake failed' and record.exc_info:
            exc = record.exc_info[1]
            cause = exc.__cause__ if exc is not None and exc.__cause__ is not None else exc
            record.msg, record.args = 'request not understood: %s', (cause,)
            record.exc_info = record.exc_text = None
            record.levelno, record.levelname = logging.WARNING, 'WARNING'   # the client's fault
        return True


logging.getLogger('websockets.server').addFilter(_OneLineHandshakeFailure())

HERE       = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, 'static')
PORT       = 8766
WS_PATH    = '/ws'
SESSION    = os.environ.get('TMUX_SESSION', 'web')
AUTH_PATH     = '/auth/session'
VENDOR_PREFIX = '/vendor/'

MAX_CONNECTIONS = 8
MAX_INPUT_BYTES = 8 * 1024
MAX_CLIENT_LOG_CHARS = 200
MAX_OUTBOUND_QUEUE_BYTES = 1024 * 1024
WS_MAX_MESSAGE_BYTES = 64 * 1024
CONTROL_RATE = 30.0
INPUT_RATE_BYTES = 128 * 1024.0
INPUT_BURST_BYTES = 256 * 1024.0

ACCESS = AccessController.from_env()
# Where tmux may run: this machine first, then the ssh_config aliases in
# WEB_TMUX_SSH_HOSTS. The browser can only ever name one of these.
HOSTS: dict[str, TmuxHost] = {h.name: h for h in (LOCAL_HOST, *tmux_hosts.hosts_from_env())}
DIRECTORY = tmux_hosts.HostDirectory(HOSTS.values(), on_change=lambda: _on_hosts_changed())
tmux = None  # TmuxControl
_active_connections: set[ServerConnection] = set()
_clients: set = set()   # ClientConnection, subscribed to tmux output or not
_allowed_sessions: dict[str, set[str]] = {}   # per host
_allowed_windows: set[str] = set()            # the active view's window IDs
_allowed_panes: set[str] = set()
_layout_lock = asyncio.Lock()   # save/restore/delete run one at a time
_host_lock = asyncio.Lock()     # one host switch at a time
_last_size: tuple[int, int] | None = None   # the active tab's last refresh-client -C
ASKPASS: askpass.AskpassBroker | None = None
# Sign-in prompts waiting on a browser: id -> (the client asked, its answer)
_auth_prompts: dict[str, tuple[object, asyncio.Future]] = {}
AUTH_PROMPT_TIMEOUT = askpass.HELPER_TIMEOUT - 10
_AUTH_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,32}$')
_restore_seq = 0
# How often the panes are looked at for a coding agent's state. Each look is
# one list-panes plus one capture per candidate. It goes on with no browser
# connected, so a turn that ends meanwhile is still marked finished.
AGENT_STATUS_INTERVAL = 2.0
# The other hosts are looked at over ssh, less often, and only while a
# browser is connected: two ssh calls a look, and none to keep a connection
# up for no one. Their state is shown until it is this old.
AGENT_REMOTE_INTERVAL = 10.0
AGENT_REMOTE_STALE = 3 * AGENT_REMOTE_INTERVAL
# A host's screens all come back in one ssh call.
AGENT_CAPTURE_LIMIT = 4 * 1024 * 1024
_agent_status_msg: str | None = None   # the latest agent_status sent
_agent_hosts: dict[str, agent_status.HostAgents] = {}
_agent_remote_polls: dict[str, asyncio.Task] = {}


def _single_header(headers, name: str) -> str | None:
    values = headers.get_all(name) or []
    return values[0] if len(values) == 1 else None


class TokenBucket:
    def __init__(self, rate: float, capacity: float) -> None:
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.updated = time.monotonic()

    def consume(self, amount: float = 1.0) -> bool:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if amount > self.tokens:
            return False
        self.tokens -= amount
        return True


def _cache_headers(path: str) -> tuple[tuple[str, str], ...]:
    """Caching rules per kind of response.

    `no-store` on the document would be the safe default, but it also makes the
    page ineligible for the back/forward cache in every major browser: a tab
    that has been away for a while can then only come back by re-fetching the
    document, and on a phone that request lands exactly when the network is
    least likely to answer. Nothing served here is secret — the terminal itself
    only ever travels over the WebSocket — so the shell is merely revalidated,
    the versioned vendor files are cached outright, and only the response that
    carries the session cookie stays unstored.
    """
    if path == AUTH_PATH:
        return (
            ('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0'),
            ('Pragma', 'no-cache'),
            ('Expires', '0'),
        )
    if path.startswith(VENDOR_PREFIX):
        return (('Cache-Control', 'public, max-age=31536000, immutable'),)
    return (('Cache-Control', 'no-cache'),)


def _security_headers() -> tuple[tuple[str, str], ...]:
    connect_sources = ' '.join(("'self'", *ACCESS.csp_connect_sources))
    csp = '; '.join((
        "default-src 'self'",
        "base-uri 'none'",
        f'connect-src {connect_sources}',
        "font-src 'self'",
        "form-action 'none'",
        "frame-ancestors 'none'",
        "img-src 'self' data:",
        "object-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "worker-src 'self'",   # the app shell's service worker, /sw.js
    ))
    return (
        ('Content-Security-Policy', csp),
        ('Cross-Origin-Opener-Policy', 'same-origin'),
        ('Cross-Origin-Resource-Policy', 'same-origin'),
        # The page writes what pane applications copy (tmux paste buffers) to
        # the OS clipboard; reading the clipboard stays off.
        ('Permissions-Policy', 'clipboard-read=(), clipboard-write=(self)'),
        ('Referrer-Policy', 'no-referrer'),
        ('X-Content-Type-Options', 'nosniff'),
        ('X-Frame-Options', 'DENY'),
    )


# Shown in the browser on a 403. It names no setting or identity: the reason
# goes to server.log, for whoever runs the server.
FORBIDDEN_TEXT = (
    'web-tmux: this address or Tailscale user is not allowed here.\n'
    'The reason is in server.log on the web-tmux server.\n'
)


def _http_response(
    connection: ServerConnection,
    status: HTTPStatus,
    path: str,
    body: bytes = b'',
    headers: tuple[tuple[str, str], ...] = (),
) -> Response:
    """A plain HTTP answer, sent in place of a WebSocket handshake."""
    all_headers = Headers([
        ('Date', formatdate(usegmt=True)),
        ('Connection', 'close'),
        *headers,
        *_cache_headers(path),
        *_security_headers(),
    ])
    if status not in (HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED):
        all_headers['Content-Length'] = str(len(body))
    # websockets drops the connection as soon as the handshake returns, and
    # by default the handshake returns with up to a quarter of its write
    # limit still queued. A limit of zero makes it wait for the last byte.
    connection.transport.set_write_buffer_limits(0)
    log.info('http %s %d', path[:128], status)
    return Response(status.value, status.phrase, all_headers, body)


def _static_file(path: str) -> str | None:
    """The file under STATIC_DIR a request path names, or None: only regular
    files, nothing hidden, and nothing outside STATIC_DIR by way of `..`, an
    encoded slash or a symlink. A directory means its index.html."""
    parts = [part for part in unquote(path).split('/') if part]
    if any(part.startswith('.') or '\\' in part or '\0' in part for part in parts):
        return None
    candidate = os.path.join(STATIC_DIR, *parts)
    if os.path.isdir(candidate):
        candidate = os.path.join(candidate, 'index.html')
    root = os.path.realpath(STATIC_DIR)
    real = os.path.realpath(candidate)
    if os.path.commonpath((root, real)) != root or not os.path.isfile(real):
        return None
    return real


def _static_response(connection: ServerConnection, request: Request, path: str) -> Response:
    file_path = _static_file(path)
    if file_path is None:
        return _http_response(connection, HTTPStatus.NOT_FOUND, path)
    stat = os.stat(file_path)
    etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
    headers = (('ETag', etag), ('Last-Modified', formatdate(stat.st_mtime, usegmt=True)))
    # The shell is revalidated on every use (see _cache_headers); an
    # unchanged file costs a 304 rather than the whole of it.
    supplied = _single_header(request.headers, 'If-None-Match') or ''
    if etag in (tag.strip() for tag in supplied.split(',')):
        return _http_response(connection, HTTPStatus.NOT_MODIFIED, path, headers=headers)
    with open(file_path, 'rb') as stream:
        body = stream.read()
    content_type = mimetypes.guess_type(file_path)[0] or 'application/octet-stream'
    return _http_response(connection, HTTPStatus.OK, path, body,
                          (('Content-Type', content_type), *headers))


def _pane_id(value) -> str:
    if not isinstance(value, str):
        return ''
    return value if value.startswith('%') and value[1:].isdigit() else ''


def _window_id(value) -> str:
    return value if isinstance(value, str) and re.fullmatch(r'@[0-9]+', value) else ''


def _session_name(value) -> str:
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value or len(value) > 128 or any(ch in value for ch in '\r\n\0:'):
        return ''
    return value


def _window_name(value) -> str:
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value or len(value) > 128 or any(ch in value for ch in '\r\n\0'):
        return ''
    return value


def _layout_name(value) -> str:
    # Layout slot names are store keys, not tmux targets, so they are checked
    # for shape only — _allowed_sessions can't help here, since a slot names a
    # session that may not exist yet (that's the point of restoring it).
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value or len(value) > layout_store.MAX_SLOT_NAME:
        return ''
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in value):
        return ''
    return value


def _tmux_quote(value: str) -> str:
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'on'}
    return False


def _hosts_payload(state: dict | None = None) -> list[dict]:
    """Every host and its sessions, for the sidebar. The active host's list
    comes from `state` (its control client) when there is one."""
    active = tmux.host.name
    hosts = DIRECTORY.snapshot()
    for entry in hosts:
        entry['active'] = entry['host'] == active
        if entry['active'] and state is not None:
            entry.update(reachable=True, code='', sessions=state['sessions'])
        else:
            for session in entry['sessions']:
                session['active'] = entry['active'] and session['name'] == tmux.session
    return hosts


def _view_message(msg_type: str, state: dict, *, with_layout: bool = True) -> str:
    msg = {
        'type':        msg_type,
        # Which host's pane ids these are. The browser echoes it back on
        # everything aimed at a pane (see _stale_view).
        'gen':         tmux.target_gen,
        'host':        state.get('host', LOCAL),
        'session':     state['session'],
        'sessions':    state['sessions'],
        'hosts':       _hosts_payload(state),
        'windows':     state['windows'],
        'panes':       state['panes'],
        'active_pane': state['active_pane'],
    }
    if with_layout:
        msg['layout'] = state.get('layout', '')
        msg['layout_panes'] = parse_layout(state.get('layout', ''))
    return json.dumps(msg)


async def _send_current_view(websocket, msg_type: str = 'window_switched') -> None:
    state = await tmux.get_initial_state()
    _update_allowed_targets(state)
    await websocket.send(_view_message(msg_type, state))


async def _send_state(websocket) -> None:
    state = await tmux.get_initial_state()
    _update_allowed_targets(state)
    await websocket.send(_view_message('state', state, with_layout=False))


def _on_hosts_changed() -> None:
    if tmux is None:
        return
    for name in HOSTS:
        if name != tmux.host.name:
            _allowed_sessions[name] = DIRECTORY.sessions(name)
    data = json.dumps({'type': 'hosts', 'hosts': _hosts_payload()})
    for client in list(_clients):
        client.enqueue(data)


def _refresh_hosts_soon(force: bool = False) -> None:
    # Never awaited by a message handler: a host that doesn't answer must not
    # hold up the connection that happened to ask.
    asyncio.ensure_future(DIRECTORY.refresh_all(force))


async def _run_tmux(*args: str, host: TmuxHost | None = None) -> int:
    rc, _, _ = await tmux_hosts.run(host or tmux.host, *args)
    return rc


async def _run_tmux_capture(*args: str, host: TmuxHost | None = None) -> tuple[int, str]:
    """Like _run_tmux, but hands back stdout. Used where failure must be seen —
    TmuxControl.send_command reports %error as success, so it can't be trusted
    for save/restore."""
    rc, out, _ = await tmux_hosts.run(host or tmux.host, *args)
    return rc, out


async def _run_tmux_size_safe(*args: str, host: TmuxHost | None = None) -> int:
    # Keep window-size=latest so the active control client size is reflected in
    # the current window. Reassert it around mutating commands for tmux 3.6a.
    await _run_tmux('set-option', '-g', 'window-size', 'latest', host=host)
    try:
        return await _run_tmux(*args, host=host)
    finally:
        await _run_tmux('set-option', '-g', 'window-size', 'latest', host=host)


# ──────────────────────────────────────────── WebSocket

class ClientConnection:
    """WebSocket wrapper with a bounded queue for unsolicited terminal output."""

    def __init__(self, websocket: ServerConnection) -> None:
        self.websocket = websocket
        self.remote_address = websocket.remote_address
        self.control_bucket = TokenBucket(CONTROL_RATE, CONTROL_RATE)
        self.input_bucket = TokenBucket(INPUT_RATE_BYTES, INPUT_BURST_BYTES)
        self._queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
        self._queued_bytes = 0
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._close_task = None
        self._writer_task = asyncio.create_task(self._writer())
        self.upload = None      # the _Upload under way, if any
        self.download = None    # the _Download under way, if any

    async def send(self, data: str | bytes) -> None:
        async with self._send_lock:
            await self.websocket.send(data)

    def enqueue(self, data: str) -> bool:
        if self._closed:
            return False
        size = len(data.encode('utf-8'))
        if self._queued_bytes + size > MAX_OUTBOUND_QUEUE_BYTES:
            if self._close_task is None:
                self._close_task = asyncio.create_task(
                    self.websocket.close(code=1013, reason='client is too slow')
                )
            return False
        self._queued_bytes += size
        self._queue.put_nowait((data, size))
        return True

    async def _writer(self) -> None:
        try:
            while True:
                data, size = await self._queue.get()
                self._queued_bytes -= size
                async with self._send_lock:
                    await self.websocket.send(data)
        except (ConnectionClosed, asyncio.CancelledError):
            pass
        except Exception as exc:
            log.warning('broadcast writer stopped: %s', type(exc).__name__)

    async def close(self, code: int, reason: str) -> None:
        await self.websocket.close(code=code, reason=reason)

    async def stop(self) -> None:
        self._closed = True
        self._writer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._writer_task
        if self._close_task is not None:
            with contextlib.suppress(Exception):
                await self._close_task


class PolicyViolation(ValueError):
    pass


def _update_allowed_targets(state: dict) -> None:
    global _allowed_windows, _allowed_panes
    host = state.get('host', LOCAL)
    _allowed_sessions[host] = {item['name'] for item in state.get('sessions', [])}
    _allowed_windows = {item['id'] for item in state.get('windows', [])}
    _allowed_panes = {item['id'] for item in state.get('panes', [])}
    DIRECTORY.set_sessions(host, state.get('sessions', []))


def _active_host() -> str:
    return tmux.host.name if tmux is not None else LOCAL


def _msg_host(msg: dict) -> str:
    """The host a message is about: its `host` field, else the active one."""
    host = msg.get('host')
    if host is None:
        return _active_host()
    if not isinstance(host, str) or host not in HOSTS:
        raise PolicyViolation('unknown host')
    return host


def _stale_view(msg: dict) -> bool:
    """True for a pane message composed against an earlier host.

    Pane ids are per tmux server: '%3' after a host switch is a different
    pane on a different machine. A browser that hasn't processed the new
    `init` yet — another tab, a phone flushing keystrokes on wake — still
    sends ids from the old view, and they may well be valid on the new host.
    `gen` says which view it was looking at.
    """
    return 'gen' in msg and msg['gen'] != tmux.target_gen


_WINDOW_MESSAGES = {'kill_window', 'rename_window', 'select_window'}

_MESSAGE_FIELDS = {
    # `gen` is required on input: keystrokes are what must never reach the
    # wrong machine.
    'input': ({'type', 'pane', 'data', 'gen'}, {'pane', 'data', 'gen'}),
    'client_active': ({'type'}, set()),
    'client_log': ({'type', 'text'}, {'text'}),
    'resize': ({'type', 'cols', 'rows'}, {'cols', 'rows'}),
    # `host` on window messages names the host the browser was looking at;
    # one sent just before a host switch is dropped instead of hitting the
    # same window index on the new host.
    'new_window': ({'type', 'host'}, set()),
    'new_session': ({'type', 'name', 'host'}, set()),
    'select_session': ({'type', 'session', 'host'}, {'session'}),
    'rename_session': ({'type', 'session', 'name', 'host'}, {'session', 'name'}),
    'rename_window': ({'type', 'window', 'name', 'host', 'gen'}, {'window', 'name'}),
    'kill_session': ({'type', 'session', 'host'}, {'session'}),
    'kill_window': ({'type', 'window', 'host', 'gen'}, {'window'}),
    'split_window': ({'type', 'direction', 'pane', 'gen'}, {'direction'}),
    'get_snapshot': ({'type', 'pane', 'gen'}, {'pane'}),
    'get_history': ({'type', 'pane', 'lines', 'gen'}, {'pane'}),
    'get_state': ({'type'}, set()),
    'get_current_view': ({'type'}, set()),
    'select_pane': ({'type', 'pane', 'force_zoom', 'toggle_zoom', 'gen'}, {'pane'}),
    'select_window': ({'type', 'window', 'host', 'gen'}, {'window'}),
    'refresh_hosts': ({'type'}, set()),
    'connect_host': ({'type', 'host'}, {'host'}),
    'disconnect_host': ({'type', 'host'}, {'host'}),
    'host_auth_answer': ({'type', 'id', 'answer', 'cancel'}, {'id'}),
    'list_layouts': ({'type'}, set()),
    'save_layout': ({'type', 'name', 'overwrite'}, {'name'}),
    'restore_layout': ({'type', 'name', 'mode'}, {'name'}),
    'delete_layout': ({'type', 'name'}, {'name'}),
    # `id` is echoed back: the browser only listens for its latest request.
    # list_dir with no `path` starts from `pane`'s cwd, or from $HOME.
    'list_dir': ({'type', 'id', 'host', 'path', 'pane', 'gen'}, {'host'}),
    # `image` reads the whole file, up to IMAGE_READ_LIMIT, for an <img>.
    'read_file': ({'type', 'id', 'host', 'path', 'image'}, {'host', 'path'}),
    # File transfers (see "file transfer" below). The bytes go as binary frames.
    'upload_start': ({'type', 'id', 'host', 'dir', 'name', 'size'},
                     {'id', 'host', 'dir', 'name', 'size'}),
    'download_start': ({'type', 'id', 'host', 'path'}, {'id', 'host', 'path'}),
    'download_ack': ({'type', 'id', 'received'}, {'id', 'received'}),
    'transfer_cancel': ({'type', 'id'}, {'id'}),
}

_RESTORE_MODES = {'auto', 'replace', 'duplicate', 'skip'}


def _validated_message(raw: str | bytes) -> dict:
    if not isinstance(raw, str):
        raise PolicyViolation('binary messages are not supported')
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PolicyViolation('invalid JSON') from exc
    if not isinstance(msg, dict):
        raise PolicyViolation('message must be an object')
    msg_type = msg.get('type')
    if not isinstance(msg_type, str) or msg_type not in _MESSAGE_FIELDS:
        raise PolicyViolation('unknown message type')
    allowed, required = _MESSAGE_FIELDS[msg_type]
    if set(msg) - allowed or required - set(msg):
        raise PolicyViolation('invalid message fields')
    if 'gen' in msg and (isinstance(msg['gen'], bool) or not isinstance(msg['gen'], int)
                         or msg['gen'] < 0):
        raise PolicyViolation('invalid view generation')

    if msg_type == 'input':
        pane, data = _pane_id(msg['pane']), msg['data']
        # Whether the pane is in the current window is checked when the
        # message is handled (_known_pane): a browser can be a moment behind.
        if not pane or not isinstance(data, str) or not data:
            raise PolicyViolation('invalid input target or data')
        if len(data.encode('utf-8')) > MAX_INPUT_BYTES:
            raise PolicyViolation('input is too large')
    elif msg_type == 'client_log':
        text = msg['text']
        # Control characters would let a client forge whole log lines.
        if (not isinstance(text, str) or not text
                or len(text) > MAX_CLIENT_LOG_CHARS
                or any(ch < ' ' or ch == '\x7f' for ch in text)):
            raise PolicyViolation('invalid client log')
    elif msg_type == 'resize':
        cols, rows = msg['cols'], msg['rows']
        if (isinstance(cols, bool) or not isinstance(cols, int) or not 10 <= cols <= 500
                or isinstance(rows, bool) or not isinstance(rows, int) or not 5 <= rows <= 200):
            raise PolicyViolation('invalid terminal size')
    elif msg_type == 'new_session':
        _msg_host(msg)
        name = msg.get('name')
        if name not in ('', None) and (not isinstance(name, str) or not _session_name(name)):
            raise PolicyViolation('invalid session name')
    elif msg_type in {'select_session', 'kill_session'}:
        sessions = _allowed_sessions.get(_msg_host(msg), set())
        if not isinstance(msg['session'], str) or _session_name(msg['session']) not in sessions:
            raise PolicyViolation('unknown session')
    elif msg_type == 'rename_session':
        sessions = _allowed_sessions.get(_msg_host(msg), set())
        if (not isinstance(msg['session'], str) or _session_name(msg['session']) not in sessions
                or not isinstance(msg['name'], str) or not _session_name(msg['name'])):
            raise PolicyViolation('invalid session rename')
    elif msg_type == 'new_window':
        _msg_host(msg)
    elif msg_type in {'connect_host', 'disconnect_host'}:
        if _msg_host(msg) == LOCAL:
            raise PolicyViolation('unknown host')
    elif msg_type == 'host_auth_answer':
        if not isinstance(msg['id'], str) or not _AUTH_ID_RE.match(msg['id']):
            raise PolicyViolation('invalid sign-in prompt')
        answer = msg.get('answer', '')
        # The helper hands ssh one line: a newline would end the answer early.
        if (not isinstance(answer, str) or len(answer) > askpass.MAX_ANSWER
                or any(ch in answer for ch in '\r\n\0')):
            raise PolicyViolation('invalid sign-in answer')
        if 'cancel' in msg and not isinstance(msg['cancel'], bool):
            raise PolicyViolation('invalid sign-in answer')
    elif msg_type in _WINDOW_MESSAGES:
        _msg_host(msg)
        window = msg['window']
        # A cached client may still send an index. Accept the message so its
        # connection stays up, but never use the index to target a command.
        if _window_id(window):
            if 'host' not in msg or 'gen' not in msg:
                raise PolicyViolation('missing window view')
        elif type(window) is not int or window < 0:
            raise PolicyViolation('unknown window')
        if msg_type == 'rename_window' and not _window_name(msg['name']):
            raise PolicyViolation('invalid window rename')
    elif msg_type == 'split_window':
        if not isinstance(msg['direction'], str) or msg['direction'] not in {'h', 'v'}:
            raise PolicyViolation('invalid split direction')
        if 'pane' in msg and msg['pane'] not in ('', None) and not _pane_id(msg['pane']):
            raise PolicyViolation('unknown pane')
    elif msg_type in {'get_snapshot', 'get_history', 'select_pane'}:
        if not _pane_id(msg['pane']):
            raise PolicyViolation('unknown pane')
        if msg_type == 'get_history' and 'lines' in msg:
            lines = msg['lines']
            if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= SNAPSHOT_SCROLLBACK_LINES:
                raise PolicyViolation('invalid history size')
        if msg_type == 'select_pane':
            for key in ('force_zoom', 'toggle_zoom'):
                if key in msg and not isinstance(msg[key], bool):
                    raise PolicyViolation('invalid zoom flag')
    elif msg_type in {'save_layout', 'restore_layout', 'delete_layout'}:
        if not _layout_name(msg['name']):
            raise PolicyViolation('invalid layout name')
        if msg_type == 'save_layout' and 'overwrite' in msg and not isinstance(msg['overwrite'], bool):
            raise PolicyViolation('invalid overwrite flag')
        if msg_type == 'restore_layout' and 'mode' in msg and msg['mode'] not in _RESTORE_MODES:
            raise PolicyViolation('invalid restore mode')
    elif msg_type in {'list_dir', 'read_file'}:
        _msg_host(msg)
        req_id = msg.get('id', 0)
        if isinstance(req_id, bool) or not isinstance(req_id, int) or not 0 <= req_id < 2 ** 31:
            raise PolicyViolation('invalid request id')
        # Only the type is checked here. A path the host-side scripts can't
        # take — one through a name with a newline in it, say — is answered
        # with invalid_path rather than a closed socket.
        if 'path' in msg and not isinstance(msg['path'], str):
            raise PolicyViolation('invalid path')
        if 'pane' in msg and not _pane_id(msg['pane']):
            raise PolicyViolation('unknown pane')
        if 'image' in msg and not isinstance(msg['image'], bool):
            raise PolicyViolation('invalid image flag')
    elif msg_type in {'upload_start', 'download_start', 'download_ack', 'transfer_cancel'}:
        if not _transfer_id(msg['id']):
            raise PolicyViolation('invalid transfer id')
        if 'host' in msg:
            _msg_host(msg)
        # Like list_dir's path, a dir, name or path the host can't take is
        # answered with an error, not a closed socket: only types are checked.
        for key in ('dir', 'name', 'path'):
            if key in msg and not isinstance(msg[key], str):
                raise PolicyViolation('invalid transfer target')
        for key in ('size', 'received'):
            if key in msg and (isinstance(msg[key], bool) or not isinstance(msg[key], int)
                               or msg[key] < 0):
                raise PolicyViolation('invalid transfer size')
    return msg


_resize_master = None   # only the active browser tab/device may send resize


async def ws_handler(websocket: ServerConnection) -> None:
    global _resize_master
    if len(_active_connections) >= MAX_CONNECTIONS:
        await websocket.close(code=1013, reason='too many connections')
        return

    client = ClientConnection(websocket)
    _active_connections.add(websocket)
    _clients.add(client)
    log.info('ws connect %s', websocket.remote_address)
    if _resize_master is None:
        _resize_master = client
    tmux.subscribers.append(client)
    try:
        state = await tmux.get_initial_state()
        _update_allowed_targets(state)
        await client.send(_view_message('init', state))
        await client.send(_agent_status_message())
        _refresh_hosts_soon()

        async for raw in websocket:
            try:
                if isinstance(raw, bytes):
                    # An upload's bytes, or a stale frame from one just
                    # cancelled: that costs a control token like any message.
                    if _on_upload_chunk(client, raw):
                        continue
                    msg = None
                else:
                    msg = _validated_message(raw)
            except PolicyViolation as exc:
                log.warning('ws policy violation: %s', exc)
                await client.close(1008, str(exc)[:120])
                break
            if msg is None:
                if not client.control_bucket.consume():
                    await client.close(1008, 'control rate exceeded')
                    break
                continue
            if msg['type'] == 'download_ack' and _on_download_ack(client, msg):
                continue
            if msg['type'] == 'input':
                charge = max(64, len(msg['data'].encode('utf-8')))
                if not client.input_bucket.consume(charge):
                    await client.close(1008, 'input rate exceeded')
                    break
            elif not client.control_bucket.consume():
                await client.close(1008, 'control rate exceeded')
                break
            await _handle_msg(client, msg)

    except ConnectionClosed:
        pass
    except Exception as exc:
        log.error('ws error: %s', type(exc).__name__)
    finally:
        _clients.discard(client)
        _stop_transfers(client)
        for owner, answer in list(_auth_prompts.values()):
            if owner is client and not answer.done():
                answer.set_result(None)
        if client in tmux.subscribers:
            tmux.subscribers.remove(client)
        if client is _resize_master:
            _resize_master = tmux.subscribers[-1] if tmux.subscribers else None
        _active_connections.discard(websocket)
        await client.stop()
        log.info('ws disconnect %s', websocket.remote_address)


class _RestoreFailed(Exception):
    pass


async def _send_layouts(websocket, store: dict | None = None) -> None:
    if store is None:
        store = layout_store.load_store()
    await websocket.send(json.dumps({
        'type':    'layouts',
        'layouts': layout_store.slot_summaries(store),
    }))


async def _send_layout_error(websocket, name: str, code: str) -> None:
    # Fixed codes only — tmux's own error text never reaches the browser.
    await websocket.send(json.dumps({'type': 'layout_error', 'name': name, 'code': code}))


async def _live_sessions_info(host: TmuxHost | None = None) -> dict[str, bool]:
    """{session_name: attached} for every session currently running."""
    rc, raw = await _run_tmux_capture(
        'list-sessions', '-F', '#{session_name}\t#{session_attached}', host=host)
    if rc != 0:
        return {}
    info: dict[str, bool] = {}
    for line in raw.splitlines():
        name, _, attached = line.partition('\t')
        if name:
            info[name] = attached not in ('', '0')   # mirrors tmux_control.py's own check
    return info


async def _live_session_names(host: TmuxHost | None = None) -> set[str]:
    return set(await _live_sessions_info(host))


def _absolute_path(path: str) -> bool:
    return path.startswith('/')


async def _capture_one_session(session: str, attached: bool,
                               host: TmuxHost = LOCAL_HOST) -> dict | None:
    rc, win_raw = await _run_tmux_capture(
        'list-windows', '-t', session, '-F', layout_store.WIN_FMT, host=host)
    if rc != 0:
        return None
    rc, pane_raw = await _run_tmux_capture(
        'list-panes', '-s', '-t', session, '-F', layout_store.PANE_FMT, host=host)
    if rc != 0:
        return None
    if host.is_local:
        return layout_store.parse_session_snapshot(session, win_raw, pane_raw, attached=attached)
    # Whether a remote cwd still exists is checked on that host at restore.
    return layout_store.parse_session_snapshot(
        session, win_raw, pane_raw, attached=attached, host=host.name,
        isdir=_absolute_path, home='/')


async def _capture_host(host: TmuxHost) -> tuple[list[dict] | None, str]:
    """(sessions, '') for a host that was read; (None, code) for one that
    can't be reached, which the save skips; ([], code) when a reachable host
    failed part-way, which fails the save."""
    code = await DIRECTORY.preflight(host)
    if code:
        return None, code
    live = await _live_sessions_info(host)
    if len(live) > layout_store.MAX_SESSIONS_PER_HOST:
        return [], 'too_large'
    sessions = []
    for session, attached in live.items():
        one = await _capture_one_session(session, attached, host)
        if one is None:
            return [], 'capture_failed'
        sessions.append(one)
    return sessions, ''


async def _capture_all_sessions(name: str) -> tuple[dict | None, str, list[str]]:
    """Snapshot every currently open session, on every host, under one slot.

    All-or-nothing per reachable host: if any one session can't be read, the
    whole save is refused rather than silently saving a workspace with a
    session missing. A host that can't be reached at all is left out and
    named in the third value, so the browser can say so.
    """
    hosts = list(HOSTS.values())
    captured = await asyncio.gather(*(_capture_host(h) for h in hosts))
    sessions: list[dict] = []
    skipped: list[str] = []
    for host, (got, code) in zip(hosts, captured):
        if got is None:
            skipped.append(host.name)
            continue
        if code:
            return None, code, skipped
        sessions.extend(got)
    if not sessions:
        return None, 'capture_failed', skipped
    now = datetime.now().astimezone().isoformat(timespec='seconds')
    snap = layout_store.build_snapshot(name, sessions, now=now)
    return (snap, '', skipped) if snap else (None, 'too_large', skipped)


# Prints $HOME, then each directory named on stdin that exists. One round
# trip for a whole host's worth of cwds, and no path ever goes through a
# command line.
_DIR_CHECK = ('printf "%s\\n" "$HOME"; '
              'while IFS= read -r d; do if [ -d "$d" ]; then printf "%s\\n" "$d"; fi; done')


async def _existing_dirs(host: TmuxHost, cwds: list[str]) -> tuple[set[str], str] | None:
    """(the cwds that exist on `host`, its $HOME), or None if it didn't answer."""
    if host.is_local:
        return {d for d in cwds if os.path.isdir(d)}, os.path.expanduser('~')
    rc, out, _ = await tmux_hosts.run_shell(host, _DIR_CHECK, ''.join(f'{d}\n' for d in cwds).encode())
    lines = out.split('\n')
    if rc != 0 or not lines[0].startswith('/'):
        return None
    return set(lines[1:]) & set(cwds), lines[0]


async def _build_temp_session(session_snap: dict, temp: str, host: TmuxHost,
                              dirs: tuple[set[str], str]) -> None:
    """Run the restore plan. Raises _RestoreFailed leaving nothing but `temp`."""
    captured: dict[str, str] = {}
    first_window = ''
    existing, home = dirs

    for step in layout_store.build_restore_steps(session_snap, temp):
        op = step['op']

        if op == 'move_first_window':
            # new-session lands on base-index; nudge it to the saved index.
            if first_window and first_window != str(step['window']):
                rc = await _run_tmux('move-window',
                                     '-s', f'{step["session"]}:{first_window}',
                                     '-t', f'{step["session"]}:{step["window"]}',
                                     host=host)
                if rc != 0:
                    raise _RestoreFailed('move-window')
            continue

        argv = layout_store.cwd_fallback(
            [captured[a.key] if isinstance(a, Ref) else a for a in step['argv']], existing, home)
        rc, out = await _run_tmux_capture(*argv, host=host)
        if rc != 0:
            if op == 'layout':
                # Only the geometry is lost; the panes themselves are fine.
                log.warning('restore: select-layout failed for %s', argv[2])
                continue
            raise _RestoreFailed(op)

        if 'capture' in step:
            fields = out.strip().split('\t')
            if op == 'new_session':
                if len(fields) != 2:
                    raise _RestoreFailed(op)
                first_window, pane = fields
            else:
                pane = fields[0]
            if not pane:
                raise _RestoreFailed(op)
            captured[step['capture']] = pane


async def _restore_one_session(session_snap: dict, target: str, mode: str,
                                live: set[str], host: TmuxHost,
                                dirs: tuple[set[str], str]) -> tuple[bool, str]:
    """Rebuild one session's shape under a throwaway name, then rename it to
    `target`. Building elsewhere first means a failure costs nothing: the
    session already running under `target` (if any) is untouched until the
    very end. Returns (succeeded, the name it actually ended up under).

    Only when `target` is the session the control client is presently
    attached to (`tmux.session` on `tmux.host`) does killing/renaming it risk
    the control client itself — TmuxControl recreates tmux.session on %exit,
    so that one session needs the switch-client-before-kill dance. Every
    other session in the batch is unattached from the control client's point
    of view and can be killed/renamed directly.
    """
    global _restore_seq
    _restore_seq += 1
    temp = f'web-tmux-restore-{os.getpid()}-{_restore_seq}'
    if not _session_name(target) or temp in live:
        return False, target

    await _run_tmux('set-option', '-g', 'window-size', 'latest', host=host)
    try:
        await _build_temp_session(session_snap, temp, host, dirs)
    except _RestoreFailed as exc:
        log.warning('restore of session %r on %s failed at %s; discarding %s',
                    session_snap['session'], host.name, exc, temp)
        await _run_tmux('kill-session', '-t', temp, host=host)
        return False, target
    finally:
        await _run_tmux('set-option', '-g', 'window-size', 'latest', host=host)

    is_attached_here = host.name == tmux.host.name and target == tmux.session
    if is_attached_here:
        await tmux.send_command(f'switch-client -t {_tmux_quote(temp)}')
        tmux.session = temp
    if mode == 'replace' and target in live:
        await _run_tmux('kill-session', '-t', target, host=host)
    if await _run_tmux('rename-session', '-t', temp, target, host=host) == 0:
        if is_attached_here:
            tmux.session = target
        return True, target
    log.warning('restore: could not rename %s to %r; leaving it as-is', temp, target)
    if is_attached_here:
        tmux.session = temp
    return True, temp


async def _restore_host(host_name: str, sessions: list[dict], mode: str) -> list[dict]:
    """Restore one host's share of a snapshot; one result per session."""
    def failed(reason: str) -> list[dict]:
        return [{'host': host_name, 'session': s['session'], 'target': s['session'],
                 'status': 'failed', 'reason': reason} for s in sessions]

    host = HOSTS.get(host_name)
    if host is None:
        return failed('host_not_configured')
    code = await DIRECTORY.preflight(host)
    if code:
        return failed(code)
    dirs = await _existing_dirs(host, layout_store.snapshot_cwds(sessions))
    if dirs is None:
        return failed('unreachable')

    live = await _live_session_names(host)
    # Names already spoken for in this batch, kept up to date as targets are
    # picked, so a 'duplicate' rename can't land on another session this same
    # snapshot is about to (re)create.
    reserved = set(live) | {s['session'] for s in sessions}
    results: list[dict] = []
    for session_snap in sessions:
        target = session_snap['session']
        if target in live and mode == 'skip':
            results.append({
                'host':    host_name,
                'session': target,
                'target':  target,
                'status':  'skipped',
            })
            continue
        # Only a real name clash gets renamed — 'duplicate' leaves every
        # non-conflicting session under its original name, it just avoids
        # replacing the ones that collide.
        if target in live and mode in ('duplicate', 'auto'):
            target = layout_store.unique_session_name(target, reserved)
        reserved.add(target)

        ok, final_target = await _restore_one_session(session_snap, target, mode, live, host, dirs)
        results.append({
            'host':    host_name,
            'session': session_snap['session'],
            'target':  final_target,
            'status':  'restored' if ok else 'failed',
        })
    return results


async def _restore_snapshot(websocket, snap: dict, mode: str) -> list[dict]:
    """Restore every session in `snap` independently — one session's (or
    one host's) failure does not stop the others. Returns a per-session
    result list; the caller reports it to the browser as `restore_result`.
    """
    # Same reason as select_window: keep this connection off the broadcast
    # list for the WHOLE batch, not just one session's build, so no other
    # session's %layout-change can overtake the window_switched that ends it.
    was_subscribed = websocket in tmux.subscribers
    if was_subscribed:
        tmux.subscribers.remove(websocket)

    results: list[dict] = []
    attached: list[bool] = []
    try:
        for host_name, sessions in layout_store.group_by_host(snap):
            results += await _restore_host(host_name, sessions, mode)
            attached += [bool(s.get('attached')) for s in sessions]

        # Focus on whichever session was attached at save time, if it came
        # back; otherwise the first one that did. Only on the host the
        # browser is already looking at: moving every browser to another
        # host is the user's call. If nothing came back here, the current
        # view is left alone.
        here = [(a, r) for a, r in zip(attached, results)
                if r['host'] == tmux.host.name and r['status'] == 'restored']
        focus = next((r['target'] for a, r in here if a), None)
        if focus is None:
            focus = next((r['target'] for _, r in here), None)
        if focus is not None:
            if focus != tmux.session:
                await tmux.send_command(f'switch-client -t {_tmux_quote(focus)}')
                tmux.session = focus
            await _send_current_view(websocket)
    finally:
        if was_subscribed:
            tmux.subscribers.append(websocket)
    if any(r['host'] != tmux.host.name for r in results):
        _refresh_hosts_soon(force=True)

    return results


async def _live_by_host(snap: dict) -> dict[str, set[str]]:
    """What's running now on each reachable host the snapshot mentions."""
    async def one(host_name: str):
        host = HOSTS.get(host_name)
        if host is None or await DIRECTORY.preflight(host):
            return host_name, None
        return host_name, await _live_session_names(host)
    pairs = await asyncio.gather(*(one(h) for h, _ in layout_store.group_by_host(snap)))
    return {h: live for h, live in pairs if live is not None}


# ──────────────────────────────────────────── host switching

async def _send_host_error(websocket, host: str, code: str) -> None:
    # Fixed codes only — ssh's and tmux's own text never reaches the browser.
    await websocket.send(json.dumps({'type': 'host_error', 'host': host, 'code': code}))


async def _switch_host(websocket, host_name: str, session: str, *, create: bool = False) -> None:
    """Move the shared control client to `session` on another host.

    Every browser follows: they all watch the one control client. Pane ids
    are per tmux server, so the old host's %3 and the new host's %3 are
    different panes — no output may reach a browser between the switch and
    the `init` that makes it drop every pane it had.
    """
    if _host_lock.locked() or _layout_lock.locked():
        await _send_host_error(websocket, host_name, 'busy')
        return
    async with _host_lock:
        host = HOSTS[host_name]
        # Check before touching the live client, so a failure changes nothing.
        code = await DIRECTORY.preflight(host)
        if code == 'auth_required':
            # Needs a password first. The sign-in waits on answers that come
            # in over this same connection, so it can't hold up its loop.
            _start_sign_in(websocket, host_name, then=lambda: _switch_host(
                websocket, host_name, session, create=create))
            return
        if not code:
            if create:
                rc = await _run_tmux_size_safe('new-session', '-d', '-s', session, host=host)
                code = 'switch_failed' if rc != 0 else ''
            else:
                rc = await _run_tmux('has-session', '-t', f'={session}', host=host)
                code = 'session_gone' if rc != 0 else ''
        if code:
            await _send_host_error(websocket, host_name, code)
            _refresh_hosts_soon(force=True)
            return

        subscribers = tmux.subscribers[:]
        tmux.subscribers.clear()
        try:
            ok = await tmux.switch_target(host, session)
            await _resend_view(subscribers)
            if not ok:
                await _send_host_error(websocket, host_name, 'switch_failed')
        finally:
            _resubscribe(subscribers)
    log.info('control client now on host=%s session=%s', tmux.host.name, tmux.session)
    _refresh_hosts_soon()


async def _disconnect_host(websocket, host_name: str) -> None:
    """Close the shared ssh connection to `host_name` and keep it closed
    until someone connects again. If the control client is there, every
    browser goes back to the local session first."""
    if _host_lock.locked() or _layout_lock.locked():
        await _send_host_error(websocket, host_name, 'busy')
        return
    async with _host_lock:
        if tmux.host.name == host_name:
            subscribers = tmux.subscribers[:]
            tmux.subscribers.clear()
            try:
                ok = await tmux.switch_target(LOCAL_HOST, SESSION)
                await _resend_view(subscribers)
            finally:
                _resubscribe(subscribers)
            if not ok:
                await _send_host_error(websocket, host_name, 'switch_failed')
                return
        DIRECTORY.disconnect(host_name)
        await tmux_hosts.stop_master(HOSTS[host_name])
    log.info('disconnected from host %s', host_name)


async def _resend_view(clients: list) -> None:
    """Queue a fresh `init` to `clients`, ahead of any output they get next."""
    state = await tmux.get_initial_state()
    _update_allowed_targets(state)
    if _last_size is not None:
        await tmux.send_command(f'refresh-client -C {_last_size[0]}x{_last_size[1]}')
    data = _view_message('init', state)
    for client in clients:
        client.enqueue(data)


def _resubscribe(clients: list) -> None:
    for client in clients:
        if not client._closed and client not in tmux.subscribers:
            tmux.subscribers.append(client)


def _on_target_changed(reason: str, previous: str, subscribers: list) -> None:
    """TmuxControl gave up on a remote host and went back to the local
    session; it has kept `subscribers` off the stream for us."""
    async def resume() -> None:
        try:
            await _resend_view(subscribers)
            data = json.dumps({'type': 'host_error', 'host': previous, 'code': reason})
            for client in subscribers:
                client.enqueue(data)
        finally:
            _resubscribe(subscribers)
        _refresh_hosts_soon(force=True)
    asyncio.ensure_future(resume())


# ──────────────────────────────────────────── signing in to a host

async def _ask_browser(client, host_name: str, prompt: str) -> str | None:
    """Show ssh's `prompt` on `client`; its answer, or None (cancelled,
    timed out, disconnected)."""
    if getattr(client, '_closed', False):
        return None
    prompt_id = secrets.token_urlsafe(12)
    answer = asyncio.get_running_loop().create_future()
    _auth_prompts[prompt_id] = (client, answer)
    log.info('sign-in prompt for host %s', host_name)
    try:
        await client.send(json.dumps({
            'type':   'host_auth_prompt',
            'id':     prompt_id,
            'host':   host_name,
            'prompt': askpass.clean_prompt(prompt),
        }))
        return await asyncio.wait_for(answer, AUTH_PROMPT_TIMEOUT)
    except (asyncio.TimeoutError, ConnectionClosed):
        return None
    finally:
        _auth_prompts.pop(prompt_id, None)
        if not answer.done() or answer.cancelled():
            with contextlib.suppress(Exception):
                await client.send(json.dumps({'type': 'host_auth_closed', 'id': prompt_id}))


async def _sign_in(client, host_name: str) -> str:
    """Start `host_name`'s shared connection, asking `client` for whatever
    passphrase or password ssh needs. '' on success, else an error code."""
    cancelled = False

    async def ask(prompt: str) -> str | None:
        nonlocal cancelled
        if cancelled:
            return None   # ssh would ask again after a refusal; don't
        answer = await _ask_browser(client, host_name, prompt)
        if answer is None:
            cancelled = True
        return answer

    DIRECTORY.connect(host_name)
    code = await tmux_hosts.ensure_master(HOSTS[host_name], ask=ask)
    if code == 'auth_required':
        code = 'auth_cancelled' if cancelled else 'auth_failed'
    await DIRECTORY.refresh(host_name, force=True)
    return code


def _start_sign_in(client, host_name: str, then=None) -> None:
    async def run() -> None:
        code = await _sign_in(client, host_name)
        if code:
            with contextlib.suppress(Exception):
                await _send_host_error(client, host_name, code)
        elif then is not None:
            await then()
    asyncio.ensure_future(run())


async def _run_on_host(host_name: str, *args: str) -> int:
    """A session command on a host the control client isn't on. The browser
    hears about the result through the `hosts` broadcast."""
    rc = await _run_tmux(*args, host=HOSTS[host_name])
    if rc != 0:
        log.warning('%s on host %s failed rc=%d', args[0], host_name, rc)
    await DIRECTORY.refresh(host_name, force=True)
    return rc


_PANE_MESSAGES = {'input', 'split_window', 'get_snapshot', 'get_history', 'select_pane'}

# Input a browser's xterm sends on its own (isAutomaticInput in app.js): query
# replies and focus reports. Every browser showing the pane replies to the
# same query, so this says nothing about which device the user is on.
_AUTOMATIC_INPUT_RE = re.compile(
    r'(?:\x1b\[[0-9;?>]*\$?[Rcnty]|\x1b\][0-9]+;[^\x07\x1b]*(?:\x1b\\|\x07)'
    r'|\x1bP[01]\$r[^\x1b]*\x1b\\|\x1b\[[IO])+')
# Mouse reports, X10 and SGR: a click or a wheel turn, not a key. Neither
# they nor automatic input acknowledges a finished agent (see Unseen).
_MOUSE_INPUT_RE = re.compile(r'(?:\x1b\[M[\s\S]{3}|\x1b\[<\d+;\d+;\d+[Mm])+')


async def _known_pane(pane: str) -> bool:
    """Whether `pane` is in the current window, re-reading the window once
    before saying no.

    The allowed set is only refreshed when someone asks for the view, so it
    lags behind tmux: a pane split off a moment ago is asked for (history,
    snapshot, keystrokes) before any get_state, and another browser may still
    be on the window this one just left. Neither is a policy violation —
    closing the socket for it made every split reconnect the browser — so the
    message is simply dropped if the pane really is elsewhere.
    """
    if pane in _allowed_panes:
        return True
    state = await tmux.get_initial_state()
    if state['panes']:   # nothing came back: tmux is not answering, keep the old set
        _update_allowed_targets(state)
    return pane in _allowed_panes


async def _handle_msg(websocket, msg: dict) -> None:
    global _resize_master, _last_size
    t = msg.get('type')

    if t in _PANE_MESSAGES and _stale_view(msg):
        return   # aimed at a pane of the host we just left
    if t in _PANE_MESSAGES and msg.get('pane') and not await _known_pane(_pane_id(msg['pane'])):
        return
    if t in _WINDOW_MESSAGES and (msg.get('host') != tmux.host.name
                                  or msg.get('gen') != tmux.target_gen
                                  or _window_id(msg.get('window')) not in _allowed_windows):
        return

    if t == 'input':
        pane = _pane_id(msg.get('pane'))
        data = msg.get('data', '')
        if not _AUTOMATIC_INPUT_RE.fullmatch(data):
            _resize_master = websocket
        if pane and data:
            # Also dropped if a switch lands while this is being written.
            await tmux.write_input(pane, data.encode('utf-8'), target_gen=msg['gen'])
            if not (_AUTOMATIC_INPUT_RE.fullmatch(data) or _MOUSE_INPUT_RE.fullmatch(data)):
                _agent_typed(pane)

    elif t == 'client_active':
        _resize_master = websocket

    elif t == 'client_log':
        # Phones have no usable dev tools, so the page reports what it saw on
        # resume here and it lands in server.log next to the HTTP requests.
        log.info('client %s', msg['text'])

    elif t == 'resize':
        if websocket is not _resize_master:
            return   # only the active tab/device may resize
        cols = int(msg.get('cols', 80))
        rows = int(msg.get('rows', 24))
        log.info('resize request cols=%d rows=%d', cols, rows)
        _last_size = (cols, rows)
        await tmux.send_command(f'refresh-client -C {cols}x{rows}')

    elif t == 'new_window':
        if msg.get('host', tmux.host.name) != tmux.host.name:
            return
        await _run_tmux_size_safe('new-window', '-t', tmux.session)
        await _send_current_view(websocket)

    elif t == 'new_session':
        import time
        name = _session_name(msg.get('name')) or f'sess-{int(time.time())}'
        host = msg.get('host', tmux.host.name)
        if host != tmux.host.name:
            await _switch_host(websocket, host, name, create=True)
            return
        was_subscribed = websocket in tmux.subscribers
        if was_subscribed:
            tmux.subscribers.remove(websocket)
        try:
            await _run_tmux_size_safe('new-session', '-d', '-s', name)
            await tmux.send_command(f'switch-client -t {_tmux_quote(name)}')
            tmux.session = name
            await _send_current_view(websocket)
        finally:
            if was_subscribed:
                tmux.subscribers.append(websocket)

    elif t == 'select_session':
        name = _session_name(msg.get('session'))
        if not name:
            return
        host = msg.get('host', tmux.host.name)
        if host != tmux.host.name:
            await _switch_host(websocket, host, name)
            return
        was_subscribed = websocket in tmux.subscribers
        if was_subscribed:
            tmux.subscribers.remove(websocket)
        try:
            await tmux.send_command(f'switch-client -t {_tmux_quote(name)}')
            tmux.session = name
            await _send_current_view(websocket)
        finally:
            if was_subscribed:
                tmux.subscribers.append(websocket)

    elif t == 'rename_session':
        current_name = _session_name(msg.get('session'))
        next_name = _session_name(msg.get('name'))
        if not current_name or not next_name or current_name == next_name:
            return
        host = tmux.host
        host_name = msg.get('host', host.name)
        args = ('rename-session', '-t', f'={current_name}', next_name)
        if host_name != host.name:
            if await _run_on_host(host_name, *args) != 0:
                await _send_host_error(websocket, host_name, 'rename_failed')
            return
        gen = tmux.target_gen
        rc = await _run_tmux(*args, host=host)
        if rc == 0 and tmux.target_gen == gen and tmux.session == current_name:
            # tmux may rewrite the requested name. Read it from the control
            # client, which stays attached to the renamed session.
            out = await tmux.send_command('display-message -p "#{session_name}"', target_gen=gen)
            actual_name = _tmux_utf8(out)
            if actual_name and tmux.target_gen == gen and tmux.session == current_name:
                tmux.session = actual_name
                await _send_current_view(websocket)
                return
        await _send_state(websocket)
        if rc != 0:
            await _send_host_error(websocket, host_name, 'rename_failed')

    elif t == 'rename_window':
        name = _window_name(msg.get('name'))
        if not name:
            return
        await _run_tmux('rename-window', '-t', msg['window'], name)
        await _send_current_view(websocket, msg_type='state')

    elif t == 'kill_session':
        name = _session_name(msg.get('session'))
        if not name:
            return
        host = msg.get('host', tmux.host.name)
        if host != tmux.host.name:
            await _run_on_host(host, 'kill-session', '-t', f'={name}')
            return
        await _run_tmux('kill-session', '-t', name)
        await _send_state(websocket)

    elif t == 'kill_window':
        await _run_tmux('kill-window', '-t', msg['window'])
        await _send_current_view(websocket, msg_type='state')

    elif t == 'split_window':
        direction = msg.get('direction', 'h')   # 'h' (side-by-side) or 'v' (top-bottom)
        flag = '-h' if direction == 'h' else '-v'
        pane = _pane_id(msg.get('pane'))
        target = f' -t {pane}' if pane else ''
        await tmux.send_command(f'split-window {flag}{target}')

    elif t == 'get_snapshot':
        pane = _pane_id(msg.get('pane'))
        if pane:
            def deliver(snap: dict) -> None:
                log.info(
                    'snapshot pane=%s bytes=%d cursor=%d,%d size=%dx%d alt=%d region=%d-%d',
                    pane,
                    len(snap['data']),
                    snap['cursor_x'],
                    snap['cursor_y'],
                    snap['pane_cols'],
                    snap['pane_rows'],
                    snap['alternate_on'],
                    snap['scroll_region_upper'],
                    snap['scroll_region_lower'],
                )
                # Queued with the broadcasts, not sent directly: the client
                # treats every output frame for this pane that arrives before
                # the snapshot as already captured and drops it.
                websocket.enqueue(json.dumps({
                    **snap,
                    'type': 'snapshot',
                    'pane': pane,
                    'data': base64.b64encode(snap['data']).decode('ascii'),
                }))

            await tmux.snapshot_pane(pane, deliver)

    elif t == 'get_history':
        pane = _pane_id(msg.get('pane'))
        if pane:
            lines = int(msg.get('lines', 2000))
            content = await tmux.capture_history(pane, lines)
            log.info('history pane=%s lines=%d bytes=%d', pane, lines, len(content))
            await websocket.send(json.dumps({
                'type': 'history',
                'pane': pane,
                'data': base64.b64encode(content).decode('ascii'),
            }))

    elif t == 'get_state':
        # Used by the client to refresh sidebar lists after pane/window changes.
        await _send_state(websocket)

    elif t == 'get_current_view':
        await _send_current_view(websocket)

    elif t == 'refresh_hosts':
        _refresh_hosts_soon(force=True)

    elif t == 'connect_host':
        _start_sign_in(websocket, msg['host'])

    elif t == 'disconnect_host':
        await _disconnect_host(websocket, msg['host'])

    elif t == 'host_auth_answer':
        # Never logged: this is a password or a key passphrase.
        entry = _auth_prompts.get(msg['id'])
        if entry is not None and entry[0] is websocket and not entry[1].done():
            entry[1].set_result(None if msg.get('cancel') else msg.get('answer', ''))

    elif t == 'select_pane':
        _resize_master = websocket
        pane = _pane_id(msg.get('pane'))
        force_zoom  = _to_bool(msg.get('force_zoom'))
        toggle_zoom = _to_bool(msg.get('toggle_zoom'))
        if pane:
            await tmux.send_command(f'select-pane -t {pane}')
            if force_zoom:
                zoomed = (await tmux.send_command(
                    f'display-message -p -t {pane} "#{{window_zoomed_flag}}"'
                )).strip()
                if zoomed != '1':
                    await tmux.send_command(f'resize-pane -Z -t {pane}')
            elif toggle_zoom:
                await tmux.send_command(f'resize-pane -Z -t {pane}')

    elif t == 'select_window':
        _resize_master = websocket
        target = msg['window']
        gen = msg['gen']
        # Suspend broadcasts to this connection while the switch is in flight.
        # Otherwise a %layout-change for the NEW window may arrive before
        # window_switched, leaving the browser confused about which window
        # the layout belongs to.
        was_subscribed = websocket in tmux.subscribers
        if was_subscribed:
            tmux.subscribers.remove(websocket)
        try:
            await tmux.send_command(f'select-window -t {target}', target_gen=gen)
            # When switching via WINDOW list, show multi-pane windows unzoomed.
            zoom_info = (await tmux.send_command(
                f'display-message -p -t {target} '
                '"#{window_zoomed_flag}|#{window_panes}|#{pane_id}"', target_gen=gen
            )).strip()
            zoom_parts = zoom_info.split('|', 2)
            zoomed = len(zoom_parts) > 0 and zoom_parts[0] == '1'
            pane_count = int(zoom_parts[1]) if len(zoom_parts) > 1 and zoom_parts[1].isdigit() else 0
            pane_id = _pane_id(zoom_parts[2] if len(zoom_parts) > 2 else '')
            if zoomed and pane_count > 1 and pane_id:
                await tmux.send_command(f'resize-pane -Z -t {pane_id}', target_gen=gen)
            await _send_current_view(websocket)
        finally:
            if was_subscribed:
                tmux.subscribers.append(websocket)

    elif t == 'list_layouts':
        await _send_layouts(websocket)

    elif t == 'save_layout':
        name = _layout_name(msg.get('name'))
        if _layout_lock.locked():
            await _send_layout_error(websocket, name, 'busy')
            return
        async with _layout_lock:
            store = layout_store.load_store()
            if name in store['slots'] and not _to_bool(msg.get('overwrite')):
                await websocket.send(json.dumps(
                    {'type': 'layout_conflict', 'name': name, 'scope': 'slot'}))
                return
            snap, code, skipped = await _capture_all_sessions(name)
            if snap is None:
                await _send_layout_error(websocket, name, code)
                return
            if not layout_store.put_slot(store, snap):
                await _send_layout_error(websocket, name, 'store_full')
                return
            try:
                layout_store.save_store(store)
            except OSError:
                log.exception('could not write the layout store')
                await _send_layout_error(websocket, name, 'save_failed')
                return
        if skipped:
            await websocket.send(json.dumps(
                {'type': 'save_result', 'name': name, 'skipped_hosts': skipped}))
        await _send_layouts(websocket)

    elif t == 'restore_layout':
        _resize_master = websocket
        name = _layout_name(msg.get('name'))
        mode = msg.get('mode') or 'auto'
        if _layout_lock.locked():
            await _send_layout_error(websocket, name, 'busy')
            return
        async with _layout_lock:
            snap = layout_store.load_store()['slots'].get(name)
            if snap is None:
                await _send_layout_error(websocket, name, 'not_found')
                return
            if mode == 'auto':
                conflicts = layout_store.conflicting_sessions(snap, await _live_by_host(snap))
                if conflicts:
                    await websocket.send(json.dumps(
                        {'type': 'layout_conflict', 'name': name,
                         'scope': 'snapshot', 'sessions': conflicts}))
                    return
            results = await _restore_snapshot(websocket, snap, mode)
            await websocket.send(json.dumps(
                {'type': 'restore_result', 'name': name, 'sessions': results}))
        await _send_layouts(websocket)

    elif t in {'list_dir', 'read_file'}:
        _queue_file_request(websocket, msg)

    elif t == 'upload_start':
        _start_upload(websocket, msg)

    elif t == 'download_start':
        _start_download(websocket, msg)

    elif t == 'download_ack':
        pass   # recorded by _on_download_ack before the rate check

    elif t == 'transfer_cancel':
        _cancel_transfer(websocket, msg['id'])

    elif t == 'delete_layout':
        name = _layout_name(msg.get('name'))
        if _layout_lock.locked():
            await _send_layout_error(websocket, name, 'busy')
            return
        async with _layout_lock:
            store = layout_store.load_store()
            if store['slots'].pop(name, None) is None:
                await _send_layout_error(websocket, name, 'not_found')
                return
            try:
                layout_store.save_store(store)
            except OSError:
                log.exception('could not write the layout store')
                await _send_layout_error(websocket, name, 'save_failed')
                return
        await _send_layouts(websocket)


# ──────────────────────────────────────────── file viewer

FILE_READ_LIMIT = 200 * 1024    # stays under tmux_hosts.CAPTURE_LIMIT with the size line
# Images go whole or not at all: a cut-off one shows nothing useful. This
# much goes out in one frame, ahead of the pane output queued behind it, so
# it is kept to what a screenshot or a plot needs.
IMAGE_READ_LIMIT = 4 * 1024 * 1024
IMAGE_READ_TIMEOUT = 30.0       # 4 MiB over a slow ssh link outlasts host.timeout
MAX_DIR_ENTRIES = 2000
MAX_FILE_PATH_BYTES = 4096
_BINARY_SNIFF_BYTES = 8192

# Both scripts take their path on stdin, never on a command line, and run the
# same way here and over ssh. Exit codes start at 10, clear of
# tmux_hosts.RC_TOO_LARGE and ssh's 255.
_FILE_ERRORS = {
    10: 'not_found',
    11: 'not_a_directory',
    12: 'permission_denied',
    13: 'is_directory',
    14: 'not_regular',
    15: 'too_large',
    tmux_hosts.RC_TOO_LARGE: 'too_large',
}

# The physical directory (an empty line means $HOME), resolving symlinks
# before `..` just as file reads do. Then one NUL-terminated "<kind> <name>" per entry,
# kind d/f/o with an l appended for a symlink, and T if the list was cut.
_LIST_DIR = (
    'IFS= read -r d; [ -n "$d" ] || d=$HOME; '
    '[ -e "$d" ] || exit 10; [ -d "$d" ] || exit 11; '
    '{ cd -P -- "$d" && [ -r . ]; } 2>/dev/null || exit 12; '
    'pwd -P || exit 12; n=0; '
    'for f in * .[!.]* ..?*; do '
    '[ -e "$f" ] || [ -L "$f" ] || continue; '
    'n=$((n + 1)); '
    f'if [ "$n" -gt {MAX_DIR_ENTRIES} ]; then printf "T\\0"; break; fi; '
    'if [ -d "$f" ]; then k=d; elif [ -f "$f" ]; then k=f; else k=o; fi; '
    'if [ -L "$f" ]; then k="${k}l"; fi; '
    'printf "%s %s\\0" "$k" "$f"; '
    'done; exit 0'
)

# The file's size on one line, then at most FILE_READ_LIMIT bytes of it.
# Anything but a regular file is refused: a FIFO or a device would hold the
# read open until the timeout, or never end.
_READ_FILE = (
    'IFS= read -r p; '
    '[ -e "$p" ] || exit 10; [ -d "$p" ] && exit 13; [ -f "$p" ] || exit 14; '
    '[ -r "$p" ] || exit 12; '
    's=$(wc -c < "$p") || exit 12; printf "%s\\n" $s; '
    f'exec head -c {FILE_READ_LIMIT} < "$p"'
)

# The same checks, then the size on one line and the whole file, or exit 15
# after the size line if the file is over IMAGE_READ_LIMIT. $((s)) drops the
# padding BSD wc puts in front of the number.
_READ_IMAGE = (
    'IFS= read -r p; '
    '[ -e "$p" ] || exit 10; [ -d "$p" ] && exit 13; [ -f "$p" ] || exit 14; '
    '[ -r "$p" ] || exit 12; '
    's=$(wc -c < "$p") || exit 12; s=$((s)); printf "%s\\n" "$s"; '
    f'[ "$s" -le {IMAGE_READ_LIMIT} ] || exit 15; '
    f'exec head -c {IMAGE_READ_LIMIT} < "$p"'
)

# What a browser will draw in an <img>, told by content, not by name.
_IMAGE_MAGIC = (
    (b'\x89PNG\r\n\x1a\n', 'image/png'),
    (b'\xff\xd8\xff', 'image/jpeg'),
    (b'GIF87a', 'image/gif'),
    (b'GIF89a', 'image/gif'),
)
_BMP_HEADER_SIZES = {12, 40, 52, 56, 64, 108, 124}
# An optional BOM, XML declaration, comments and DOCTYPE, then <svg.
_SVG_START_RE = re.compile(
    rb'(?:\xef\xbb\xbf)?\s*(?:<\?xml[^>]*>\s*)?(?:<!--.*?-->\s*|<!DOCTYPE[^>]*>\s*)*<svg[\s>]',
    re.S | re.I)


def _image_type(data: bytes) -> str:
    """The MIME type of the image in `data`, or '' if it isn't one we show."""
    for magic, mime in _IMAGE_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if data[4:8] == b'ftyp':
        # AVIF's major brand may be the generic mif1, with avif among the
        # compatible brands. HEIC shares the box but most browsers can't draw it.
        box = int.from_bytes(data[:4], 'big')
        brands = {data[8:12]} | {data[i:i + 4] for i in range(16, min(box, 64), 4)}
        return 'image/avif' if brands & {b'avif', b'avis'} else ''
    if data[:2] == b'BM' and int.from_bytes(data[14:18], 'little') in _BMP_HEADER_SIZES:
        return 'image/bmp'
    if data[:4] == b'\0\0\1\0' and data[4:6] != b'\0\0':
        return 'image/x-icon'
    if _SVG_START_RE.match(data[:4096]):
        return 'image/svg+xml'
    return ''


def _file_path(value) -> str:
    """`value` if the host-side scripts can take it as a path, else ''.

    They read it as one line of stdin, so it can't hold a line break."""
    if (not isinstance(value, str) or not value.startswith('/')
            or any(ch in value for ch in '\r\n\0')):
        return ''
    try:
        size = len(value.encode('utf-8'))
    except UnicodeEncodeError:   # a lone surrogate from a non-UTF-8 name
        return ''
    return value if size <= MAX_FILE_PATH_BYTES else ''


async def _list_dir(host: TmuxHost, path: str) -> tuple[str, dict]:
    """('', listing) or (error code, {}). An empty `path` lists $HOME."""
    rc, out, _ = await tmux_hosts.run_shell(host, _LIST_DIR, f'{path}\n'.encode())
    if rc != 0:
        return _FILE_ERRORS.get(rc, 'unavailable'), {}
    resolved, sep, rest = out.partition('\n')
    if not sep or not resolved.startswith('/'):
        return 'unavailable', {}
    entries, truncated = [], False
    for item in rest.split('\0')[:-1]:
        if item == 'T':
            truncated = True
            continue
        kind, _, name = item.partition(' ')
        if not name:
            continue
        entries.append({'name': name, 'kind': kind[0], 'link': kind.endswith('l')})
    return '', {'path': resolved, 'entries': entries, 'truncated': truncated}


async def _read_file(host: TmuxHost, path: str) -> tuple[str, dict]:
    rc, out, _ = await tmux_hosts.run_shell(host, _READ_FILE, f'{path}\n'.encode())
    if rc != 0:
        return _FILE_ERRORS.get(rc, 'unavailable'), {}
    size, sep, body = out.partition('\n')
    if not sep or not size.isdigit():
        return 'unavailable', {}
    data = body.encode('utf-8', errors='surrogateescape')   # the bytes as read
    binary = b'\0' in data[:_BINARY_SNIFF_BYTES]
    return '', {
        'path': path,
        'size': int(size),
        'truncated': int(size) > len(data),
        'binary': binary,
        'data': '' if binary else base64.b64encode(data).decode('ascii'),
    }


async def _read_image(host: TmuxHost, path: str) -> tuple[str, dict]:
    """('', image) or (error code, details). too_large comes with the size."""
    rc, out, _ = await tmux_hosts.run_shell(
        host, _READ_IMAGE, f'{path}\n'.encode(),
        limit=IMAGE_READ_LIMIT + 32, timeout=IMAGE_READ_TIMEOUT)
    size, sep, body = out.partition('\n')
    if rc == 15 and size.isdigit():
        return 'too_large', {'size': int(size)}
    if rc != 0:
        return _FILE_ERRORS.get(rc, 'unavailable'), {}
    if not sep or not size.isdigit():
        return 'unavailable', {}
    data = body.encode('utf-8', errors='surrogateescape')
    mime = _image_type(data)
    if not mime:
        return 'unsupported_image', {}
    return '', {
        'path': path,
        'size': int(size),
        'truncated': False,
        'binary': False,
        'mime': mime,
        'data': base64.b64encode(data).decode('ascii'),
    }


async def _pane_cwd(host: TmuxHost, pane) -> str:
    """`pane`'s working directory, or '' (meaning $HOME) when there's none to use."""
    pane = _pane_id(pane)
    if not pane or not await _known_pane(pane):
        return ''
    rc, out = await _run_tmux_capture('display-message', '-p', '-t', pane, '#{pane_current_path}',
                                      host=host)
    return _file_path(out.rstrip('\n')) if rc == 0 else ''


async def _answer_file_request(client, msg: dict) -> None:
    t = msg['type']
    reply = {'id': msg.get('id', 0), 'host': msg['host']}
    path = msg.get('path')
    # The viewer browses the host the browser is looking at, and only that
    # one: asking about another must never start an ssh sign-in. Taken once,
    # so a switch while the pane's cwd is looked up can't move the listing.
    host = tmux.host
    if msg['host'] != host.name or _stale_view(msg):
        code, result = 'host_changed', {}
    elif path is not None and not _file_path(path):
        code, result = 'invalid_path', {}
    elif t == 'list_dir':
        start = path if path is not None else await _pane_cwd(host, msg.get('pane'))
        code, result = await _list_dir(host, start)
    elif msg.get('image'):
        code, result = await _read_image(host, path)
    else:
        code, result = await _read_file(host, path)
    if code:
        log.info('%s on host %s failed: %s', t, msg['host'], code)
        await client.send(json.dumps({**reply, **result, 'type': 'file_error', 'request': t,
                                      'path': path, 'code': code}))
    else:
        await client.send(json.dumps({**reply, **result,
                                      'type': 'dir_listing' if t == 'list_dir' else 'file_content'}))


# client → the request waiting behind the one running for it (None if none)
_file_requests: dict = {}


def _queue_file_request(client, msg: dict) -> asyncio.Task | None:
    """Answers list_dir/read_file off the message loop, so a host that is
    slow to answer doesn't hold this browser's keystrokes behind it.

    One request runs at a time per browser. One that arrives meanwhile
    replaces any already waiting: the browser only listens for its latest id.
    Returns the task when it started one."""
    if client in _file_requests:
        _file_requests[client] = msg
        return None
    _file_requests[client] = None

    async def run(msg: dict | None) -> None:
        try:
            while msg is not None:
                await _answer_file_request(client, msg)
                msg, _file_requests[client] = _file_requests[client], None
        except ConnectionClosed:
            pass
        except Exception as exc:
            log.warning('file request failed: %s', type(exc).__name__)
        finally:
            _file_requests.pop(client, None)

    return asyncio.ensure_future(run(msg))


# ──────────────────────────────────────────── file transfer
#
# Files go between the browser and the host being viewed over the same
# WebSocket, as binary frames: a 4-byte transfer id (big-endian), then up to
# TRANSFER_CHUNK bytes. The receiver acknowledges what it has taken, and the
# sender keeps at most TRANSFER_WINDOW unacknowledged, so a transfer never
# piles up in the socket ahead of the pane output. A browser runs at most one
# upload and one download at a time; it queues the rest itself.

TRANSFER_LIMIT = 2 * 1024 ** 3
TRANSFER_CHUNK = 60 * 1024            # with its id, under WS_MAX_MESSAGE_BYTES
TRANSFER_WINDOW = 1024 * 1024
TRANSFER_ACK_EVERY = 256 * 1024
TRANSFER_IDLE_TIMEOUT = 60.0          # no progress either way for this long ends it
TRANSFER_FINISH_TIMEOUT = 60.0        # the host's last steps: a size check, publishing
MAX_FILE_NAME_BYTES = 255
MAX_UPLOAD_COLLISIONS = 999
_TRANSFER_ID_BYTES = 4

_TRANSFER_ERRORS = {
    **_FILE_ERRORS,
    16: 'incomplete',     # the upload ended short: cancelled, or the browser went away
    17: 'write_failed',   # the disk is full, say
    18: 'name_taken',     # all numbered alternatives already exist
    19: 'no_hard_links',  # the folder's file system has none, or no ln -T and no Perl
}

# The file's size on one line, then the file itself: no more than that size,
# should it grow meanwhile. Exit 15 after the size line if it is over
# TRANSFER_LIMIT.
_DOWNLOAD_FILE = (
    'IFS= read -r p; '
    '[ -e "$p" ] || exit 10; [ -d "$p" ] && exit 13; [ -f "$p" ] || exit 14; '
    '[ -r "$p" ] || exit 12; '
    's=$(wc -c < "$p") || exit 12; s=$((s)); printf "%s\\n" "$s"; '
    f'[ "$s" -le {TRANSFER_LIMIT} ] || exit 15; '
    'exec head -c "$s" < "$p"'
)

# Five lines — folder, name, the name's stem and extension, size — then the
# file's bytes, into a hidden folder of its own beside where it will go. "R"
# says the bytes can come. Once all of them are there and counted, "W" asks
# the server whether to keep them, and only a "C" back publishes the file: an
# end of input before that (a cancel, ssh going away) deletes it instead.
#
# Publishing is a hard link to exactly the name tried, which never replaces
# anything, not even a file or folder that appears meanwhile: "stem (1).ext",
# "stem (2).ext" … then. ln -T (GNU, uutils, BusyBox) makes one; elsewhere
# Perl's link() does. Which one works is tried on a scratch link before "R",
# so a host with neither, or a file system with no hard links (FAT, say),
# says so at once (exit 19) rather than after the whole upload.
_PERL_LINK = """perl -e 'exit(link($ARGV[0], $ARGV[1]) ? 0 : 1)' --"""
_UPLOAD_FILE = (
    'IFS= read -r d; IFS= read -r n; IFS= read -r b; IFS= read -r x; IFS= read -r s; '
    '[ -e "$d" ] || exit 10; [ -d "$d" ] || exit 11; '
    '{ [ -w "$d" ] && [ -x "$d" ]; } || exit 12; '
    'cd -P "$d" || exit 12; '
    'stage=$(mktemp -d ./.web-tmux-upload.XXXXXX 2>/dev/null) || exit 17; '
    't="$stage/data"; '
    "trap 'rm -f -- \"$t\" \"$stage/probe\"; rmdir -- \"$stage\"' EXIT; "
    "trap 'exit 16' HUP INT TERM PIPE; "
    ': > "$t" || exit 17; '
    'if ln -T -- "$t" "$stage/probe" 2>/dev/null; then '
    'publish() { ln -T -- "$1" "$2"; }; '
    f'elif {_PERL_LINK} "$t" "$stage/probe" 2>/dev/null; then '
    f'publish() {{ {_PERL_LINK} "$1" "$2"; }}; '
    'else exit 19; fi; '
    'rm -f -- "$stage/probe"; '
    'printf "R\\n"; '
    'head -c "$s" > "$t" || exit 17; '
    '[ "$(($(wc -c < "$t")))" -eq "$s" ] || exit 16; '
    'printf "W\\n"; IFS= read -r commit && [ "$commit" = C ] || exit 16; '
    'chmod "$(printf %o $((0666 & ~0$(umask))))" "$t" 2>/dev/null; '
    'f=$n; i=0; '
    'while :; do '
    'publish "$t" "./$f" 2>/dev/null && break; '
    '[ -e "./$f" ] || [ -L "./$f" ] || exit 17; '
    f'i=$((i + 1)); [ "$i" -le {MAX_UPLOAD_COLLISIONS} ] || exit 18; f="$b ($i)$x"; '
    'done; '
    'printf "%s\\n" "$f"'
)


def _file_name(value) -> str:
    """`value` if it can name a file in a folder, else ''."""
    if (not isinstance(value, str) or value in ('', '.', '..')
            or any(ch in value for ch in '/\r\n\0')):
        return ''
    try:
        size = len(value.encode('utf-8'))
    except UnicodeEncodeError:
        return ''
    return value if size <= MAX_FILE_NAME_BYTES else ''


def _name_parts(name: str) -> tuple[str, str]:
    """Stem and extension for a numbered alternative, reserving space for its suffix."""
    dot = name.rfind('.')
    stem, ext = (name, '') if dot <= 0 else (name[:dot], name[dot:])
    budget = MAX_FILE_NAME_BYTES - len(f' ({MAX_UPLOAD_COLLISIONS})')
    # Keep the extension intact when it fits, and always keep at least the
    # first character of the stem. Decode drops a partial UTF-8 character.
    ext_bytes = ext.encode('utf-8')[:budget - len(stem[0].encode('utf-8'))]
    ext = ext_bytes.decode('utf-8', errors='ignore')
    stem = stem.encode('utf-8')[:budget - len(ext.encode('utf-8'))].decode('utf-8', errors='ignore')
    return stem, ext


def _transfer_id(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and 0 <= value < 2 ** 31


class _Upload:
    def __init__(self, tid: int, host: TmuxHost, size: int) -> None:
        self.id = tid
        self.host = host
        self.size = size
        self.proc = None
        self.ready = False      # the host is waiting for the bytes
        self.received = 0       # taken from the browser
        self.acked = 0          # written to the host, and said so
        self.chunks: asyncio.Queue[bytes | None] = asyncio.Queue()   # None: stop
        self.cancelled = False
        self.stalled = False
        self.task = None

    def cancel(self) -> None:
        self.cancelled = True
        while not self.chunks.empty():
            self.chunks.get_nowait()
        self.chunks.put_nowait(None)


class _Download:
    def __init__(self, tid: int, host: TmuxHost) -> None:
        self.id = tid
        self.host = host
        self.proc = None
        self.sent = 0
        self.acked = 0          # what the browser says it has
        self.acked_event = asyncio.Event()
        self.cancelled = False
        self.task = None

    def cancel(self) -> None:
        self.cancelled = True
        if self.proc is not None:
            tmux_hosts.kill_process(self.proc)
        self.acked_event.set()


async def _send_transfer_error(client, tid: int, code: str, **extra) -> None:
    with contextlib.suppress(ConnectionClosed):
        await client.send(json.dumps({'type': 'transfer_error', 'id': tid, 'code': code, **extra}))


async def _finish_process(proc, timeout: float = TRANSFER_FINISH_TIMEOUT) -> int:
    """The exit status, once it has one; killed and -9 if it takes too long."""
    try:
        return await asyncio.wait_for(proc.wait(), timeout)
    except asyncio.TimeoutError:
        tmux_hosts.kill_process(proc)
        with contextlib.suppress(Exception):
            await proc.wait()
        return -signal.SIGKILL


def _transfer_target(client, msg: dict) -> tuple[TmuxHost | None, str]:
    """The host to transfer with, or the reason there is none."""
    host = tmux.host
    if msg['host'] != host.name:
        return None, 'host_changed'
    busy = getattr(client, 'upload' if msg['type'] == 'upload_start' else 'download', None)
    return (None, 'busy') if busy is not None else (host, '')


def _start_upload(client, msg: dict) -> asyncio.Task | None:
    tid = msg['id']
    host, code = _transfer_target(client, msg)
    directory, name, size = _file_path(msg['dir']), _file_name(msg['name']), msg['size']
    if not code:
        if not directory:
            code = 'invalid_path'
        elif not name:
            code = 'invalid_name'
        elif size > TRANSFER_LIMIT:
            code = 'too_large'
    if code:
        return asyncio.ensure_future(_send_transfer_error(client, tid, code))
    upload = client.upload = _Upload(tid, host, size)
    upload.task = asyncio.ensure_future(_run_upload(client, upload, directory, name))
    return upload.task


async def _run_upload(client, upload: _Upload, directory: str, name: str) -> None:
    code, result = 'unavailable', {}
    proc = None
    committing = False
    try:
        proc = upload.proc = await tmux_hosts.open_shell(upload.host, _UPLOAD_FILE)
        if proc is None:
            return
        stem, ext = _name_parts(name)
        header = '\n'.join((directory, name, stem, ext, str(upload.size))) + '\n'
        proc.stdin.write(header.encode('utf-8'))
        try:
            line = await asyncio.wait_for(proc.stdout.readline(),
                                          max(upload.host.timeout, 10.0))
        except asyncio.TimeoutError:
            line = b''
        if line == b'R\n' and not upload.cancelled:
            upload.ready = True
            await client.send(json.dumps({'type': 'upload_ready', 'id': upload.id}))
            if await _feed_upload(client, upload, proc):
                with contextlib.suppress(asyncio.TimeoutError):
                    line = await asyncio.wait_for(proc.stdout.readline(), TRANSFER_FINISH_TIMEOUT)
                    if line == b'W\n' and not upload.cancelled:
                        proc.stdin.write(b'C\n')
                        committing = True
        with contextlib.suppress(OSError):
            proc.stdin.close()
        out = b''
        with contextlib.suppress(asyncio.TimeoutError):
            out = await asyncio.wait_for(proc.stdout.readline(), TRANSFER_FINISH_TIMEOUT)
        rc = await _finish_process(proc)
        saved = out.decode('utf-8', errors='surrogateescape').rstrip('\n')
        if committing and rc == 0 and _file_name(saved):
            code, result = '', {'name': saved, 'path': _joined_path(directory, saved)}
        elif upload.cancelled and not committing:
            code = 'cancelled'
        elif upload.stalled:
            code = 'stalled'
        else:
            code = _TRANSFER_ERRORS.get(rc, 'unavailable')
    except ConnectionClosed:
        code = 'cancelled'
    finally:
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(OSError):
                proc.stdin.close()
            tmux_hosts.kill_process(proc, signal.SIGTERM)
        if getattr(client, 'upload', None) is upload:
            client.upload = None
        log.info('upload to host %s: %d bytes, %s', upload.host.name, upload.size, code or 'saved')
        if code:
            await _send_transfer_error(client, upload.id, code)
        else:
            with contextlib.suppress(ConnectionClosed):
                await client.send(json.dumps({'type': 'upload_done', 'id': upload.id, **result}))


async def _feed_upload(client, upload: _Upload, proc) -> bool:
    """Write the chunks and report whether all the bytes reached the pipe."""
    written = 0
    while written < upload.size and not upload.cancelled:
        try:
            chunk = await asyncio.wait_for(upload.chunks.get(), TRANSFER_IDLE_TIMEOUT)
        except asyncio.TimeoutError:
            upload.stalled = True
            return False
        if chunk is None or upload.cancelled:
            return False
        try:
            proc.stdin.write(chunk)
            await asyncio.wait_for(proc.stdin.drain(), TRANSFER_IDLE_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            return False   # the host stopped taking it: its exit status says why
        written += len(chunk)
        if written - upload.acked >= TRANSFER_ACK_EVERY or written == upload.size:
            upload.acked = written
            await client.send(json.dumps({'type': 'upload_ack', 'id': upload.id,
                                          'received': written}))
    return written == upload.size and not upload.cancelled


def _joined_path(directory: str, name: str) -> str:
    return f'/{name}' if directory == '/' else f'{directory}/{name}'


def _on_upload_chunk(client, data: bytes) -> bool:
    """Takes a binary frame for the upload under way. False if it belongs to
    none (one cancelled a moment ago); PolicyViolation if it goes past what
    the browser was allowed to send."""
    if len(data) <= _TRANSFER_ID_BYTES:
        raise PolicyViolation('invalid transfer frame')
    upload = getattr(client, 'upload', None)
    tid = int.from_bytes(data[:_TRANSFER_ID_BYTES], 'big')
    if upload is None or upload.id != tid or not upload.ready or upload.cancelled:
        return False
    size = len(data) - _TRANSFER_ID_BYTES
    # Full chunks except at EOF bound the window by frame count as well as bytes.
    if size != min(TRANSFER_CHUNK, upload.size - upload.received):
        raise PolicyViolation('invalid upload chunk size')
    if upload.received + size - upload.acked > TRANSFER_WINDOW:
        raise PolicyViolation('upload past its window')
    upload.received += size
    upload.chunks.put_nowait(data[_TRANSFER_ID_BYTES:])
    return True


def _start_download(client, msg: dict) -> asyncio.Task | None:
    tid = msg['id']
    host, code = _transfer_target(client, msg)
    path = _file_path(msg['path'])
    if not code and not path:
        code = 'invalid_path'
    if code:
        return asyncio.ensure_future(_send_transfer_error(client, tid, code))
    download = client.download = _Download(tid, host)
    download.task = asyncio.ensure_future(_run_download(client, download, path))
    return download.task


async def _run_download(client, download: _Download, path: str) -> None:
    code, extra = 'unavailable', {}
    proc = None
    try:
        proc = download.proc = await tmux_hosts.open_shell(download.host, _DOWNLOAD_FILE)
        if proc is None:
            return
        if download.cancelled:   # while ssh was starting
            tmux_hosts.kill_process(proc)
        proc.stdin.write(f'{path}\n'.encode('utf-8'))
        with contextlib.suppress(OSError):
            await proc.stdin.drain()
            proc.stdin.close()
        try:
            line = await asyncio.wait_for(proc.stdout.readline(),
                                          max(download.host.timeout, 10.0))
        except asyncio.TimeoutError:
            line = b''
        size = int(line) if line.endswith(b'\n') and line[:-1].isdigit() else -1
        if 0 <= size <= TRANSFER_LIMIT and not download.cancelled:
            await client.send(json.dumps({'type': 'download_ready', 'id': download.id,
                                          'size': size, 'name': _base_name(path)}))
            if not await _pump_download(client, download, proc):
                code = 'stalled'
                return
        if download.cancelled:
            code = 'cancelled'
            return
        rc = await _finish_process(proc)
        if download.cancelled:
            code = 'cancelled'
        elif rc == 15 and size >= 0:
            code, extra = 'too_large', {'size': size}
        elif rc != 0:
            code = _TRANSFER_ERRORS.get(rc, 'unavailable')
        elif download.sent != size:
            code = 'changed'
        else:
            code = ''
    except ConnectionClosed:
        code = 'cancelled'
    finally:
        if proc is not None:
            with contextlib.suppress(asyncio.TimeoutError, OSError):
                await asyncio.wait_for(tmux_hosts.stop_shell(proc), TRANSFER_FINISH_TIMEOUT)
        if getattr(client, 'download', None) is download:
            client.download = None
        log.info('download from host %s: %d bytes, %s', download.host.name, download.sent,
                 code or 'sent')
        if code:
            await _send_transfer_error(client, download.id, code, **extra)
        else:
            with contextlib.suppress(ConnectionClosed):
                await client.send(json.dumps({'type': 'download_done', 'id': download.id,
                                              'size': download.sent}))


async def _pump_download(client, download: _Download, proc) -> bool:
    """Sends the file as the browser takes it; False if it stopped taking it
    (or the host stopped sending) for TRANSFER_IDLE_TIMEOUT."""
    head = download.id.to_bytes(_TRANSFER_ID_BYTES, 'big')
    while not download.cancelled:
        # A whole chunk must fit: the browser holds us to the window.
        while (download.sent + TRANSFER_CHUNK - download.acked > TRANSFER_WINDOW
               and not download.cancelled):
            download.acked_event.clear()
            try:
                await asyncio.wait_for(download.acked_event.wait(), TRANSFER_IDLE_TIMEOUT)
            except asyncio.TimeoutError:
                return False
        if download.cancelled:
            return True
        try:
            chunk = await asyncio.wait_for(proc.stdout.read(TRANSFER_CHUNK), TRANSFER_IDLE_TIMEOUT)
        except asyncio.TimeoutError:
            return False
        if not chunk or download.cancelled:
            return True
        await client.send(head + chunk)
        download.sent += len(chunk)
    return True


def _on_download_ack(client, msg: dict) -> bool:
    """Records how much of its download the browser has. True if the ack
    moved it on by a chunk or more (or to the end): those need no control
    token, as at most one is due per chunk sent."""
    download = getattr(client, 'download', None)
    received = msg['received']
    if download is None or download.id != msg['id'] or not download.acked <= received <= download.sent:
        return False
    moved = received - download.acked
    download.acked = received
    download.acked_event.set()
    return moved >= TRANSFER_CHUNK or (moved > 0 and received == download.sent)


def _cancel_transfer(client, tid: int) -> None:
    for transfer in (getattr(client, 'upload', None), getattr(client, 'download', None)):
        if transfer is not None and transfer.id == tid:
            transfer.cancel()


def _stop_transfers(client) -> None:
    """The browser went away: neither side of its transfers is wanted."""
    for transfer in (getattr(client, 'upload', None), getattr(client, 'download', None)):
        if transfer is not None:
            transfer.cancel()


def _base_name(path: str) -> str:
    return path.rstrip('/').rpartition('/')[2] or '/'


# ──────────────────────────────────────────── main

def _process_request(connection: ServerConnection, request: Request):
    """Everything on the one port comes through here. A WebSocket upgrade on
    WS_PATH is checked and let through to ws_handler; anything else gets a
    plain HTTP answer — the session cookie or a static file."""
    try:
        path = urlsplit(request.path).path
    except ValueError:
        path = ''
    if request.method != 'GET':
        log.warning('HTTP request rejected: only GET is served (got %r)', request.method[:32])
        return _http_response(connection, HTTPStatus.METHOD_NOT_ALLOWED, path,
                              headers=(('Allow', 'GET'),))
    if request.protocol != 'HTTP/1.1':
        return _http_response(connection, HTTPStatus.HTTP_VERSION_NOT_SUPPORTED, path)
    upgrade = (_single_header(request.headers, 'Upgrade') or '').lower() == 'websocket'
    if upgrade and path == WS_PATH:
        return _authorize_websocket(connection, request)
    context, reason = ACCESS.authorize_http(
        _single_header(request.headers, 'Host') or '',
        _single_header(request.headers, 'Tailscale-User-Login'),
    )
    if context is None:
        log.warning('HTTP request rejected: %s path=%s', reason, path[:128])
        return _http_response(connection, HTTPStatus.FORBIDDEN, path, FORBIDDEN_TEXT.encode(),
                              (('Content-Type', 'text/plain; charset=utf-8'),))
    if upgrade:
        return _http_response(connection, HTTPStatus.NOT_FOUND, path)
    if path == AUTH_PATH:
        return _http_response(connection, HTTPStatus.NO_CONTENT, path,
                              headers=(('Set-Cookie', ACCESS.session_cookie(context)),))
    return _static_response(connection, request, path)


def _authorize_websocket(connection: ServerConnection, request: Request):
    if len(_active_connections) >= MAX_CONNECTIONS:
        return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, 'Too many connections\n')
    context, reason = ACCESS.authorize_websocket(
        origin_value=_single_header(request.headers, 'Origin'),
        host=_single_header(request.headers, 'Host') or '',
        tailscale_login=_single_header(request.headers, 'Tailscale-User-Login'),
        cookie_header=_single_header(request.headers, 'Cookie'),
    )
    if context is None:
        log.warning('WS handshake rejected: %s', reason)
        return connection.respond(HTTPStatus.FORBIDDEN, 'Forbidden\n')
    connection.web_tmux_auth = context
    return None


async def main() -> None:
    global tmux, ASKPASS

    # tmux control mode
    tmux_hosts.ensure_control_dir(HOSTS.values())
    remote = [h for h in HOSTS.values() if not h.is_local]
    # Connections left by a server that didn't get to close them (killed,
    # crashed): signed-in or not, they belong to no running server now.
    await tmux_hosts.stop_masters(remote)
    if remote:
        ASKPASS = askpass.AskpassBroker(remote[0].control_dir)
        await ASKPASS.start()
        tmux_hosts.configure_askpass(ASKPASS)
    if len(HOSTS) > 1:
        log.info('ssh hosts: %s', ', '.join(name for name in HOSTS if name != LOCAL))
    log.info('layouts: %s', layout_store.store_path())
    tmux = TmuxControl(session=SESSION, host=LOCAL_HOST,
                       fallback=(LOCAL_HOST, SESSION), on_target_changed=_on_target_changed)
    await tmux.start()
    refresher = asyncio.ensure_future(_refresh_hosts_loop())
    agent_watcher = asyncio.ensure_future(_agent_status_loop())
    remote_agent_watcher = asyncio.ensure_future(_agent_remote_loop())

    # server.sh stop sends SIGTERM. Shut down through the code below rather
    # than dying on the spot, so no ssh connection outlives the server.
    stopping = asyncio.get_running_loop().create_future()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(
            sig, lambda: stopping.done() or stopping.set_result(None))

    # One port: the page and its files over HTTP, the terminal over the
    # WebSocket on WS_PATH (see _process_request).
    log.info('listening on http://127.0.0.1:%d/', PORT)
    async with serve(
        ws_handler,
        '127.0.0.1',
        PORT,
        origins=ACCESS.allowed_origin_values,
        process_request=_process_request,
        compression=None,
        max_size=WS_MAX_MESSAGE_BYTES,
        max_queue=4,
        write_limit=32 * 1024,
        server_header=None,
        close_timeout=1,   # don't let a sleeping phone hold up a stop
    ):
        try:
            await stopping   # run until asked to stop
            log.info('stopping')
        finally:
            refresher.cancel()
            agent_watcher.cancel()
            remote_agent_watcher.cancel()
            await _shutdown_hosts()


async def _shutdown_hosts() -> None:
    with contextlib.suppress(Exception):
        await tmux._cleanup_client()
    await tmux_hosts.stop_masters(HOSTS.values())
    if ASKPASS is not None:
        await ASKPASS.stop()


def _tmux_utf8(text: str) -> str:
    # The control client reads tmux's bytes as latin-1 (see _on_readable).
    return text.encode('latin-1', errors='replace').decode('utf-8', errors='replace')


def _agent_host(name: str) -> agent_status.HostAgents:
    agents = _agent_hosts.get(name)
    if agents is None:
        agents = _agent_hosts[name] = agent_status.HostAgents()
    return agents


async def _poll_agent_status() -> bool:
    """One look at every pane on the active host; False if the control
    client moved to another host or session meanwhile.

    Screens are read here and never logged or sent on: only the verdict is."""
    gen, host = tmux.target_gen, tmux.host.name
    raw = await tmux.send_command(f'list-panes -a -F "{agent_status.LIST_FORMAT}"',
                                  target_gen=gen)
    panes = agent_status.parse_pane_list(_tmux_utf8(raw))
    candidates = [p for p in panes if agent_status.is_candidate(p.command)]
    screens: dict[str, str] = {}
    view = ''
    if candidates:
        view, *captured = await tmux.send_command_list(
            [f'display-message -p "{agent_status.VIEW_FORMAT}"']
            + [f'capture-pane -p -t {p.pane}' for p in candidates], target_gen=gen)
        screens = {p.pane: _tmux_utf8(text) for p, text in zip(candidates, captured)}
    if gen != tmux.target_gen:
        return False
    # The window on screen counts as shown only while a browser shows it;
    # with none connected, no one is looking and no one has looked away.
    seen = agent_status.viewed_panes(_tmux_utf8(view), panes) if _clients else None
    _agent_host(host).update(panes, screens, seen, time.monotonic())
    return True


async def _read_remote_agents(host: TmuxHost):
    """(panes, screens) on a host the control client is not on, over its
    own tmux commands; None if either call fails. A pane that closes
    between the two fails the second, and the next look tries again."""
    # -u: a non-interactive ssh login often has no UTF-8 locale.
    rc, raw, _ = await tmux_hosts.run(host, '-u', 'list-panes', '-a',
                                      '-F', agent_status.LIST_FORMAT)
    if rc != 0:
        return None
    panes = agent_status.parse_pane_list(raw)
    candidates = [p for p in panes if agent_status.is_candidate(p.command)]
    if not candidates:
        return panes, {}
    marker = f'web-tmux-{secrets.token_hex(16)}'
    rc, out, _ = await tmux_hosts.run(host, '-u', *agent_status.capture_args(candidates, marker),
                                      limit=AGENT_CAPTURE_LIMIT)
    screens = agent_status.split_captures(out, candidates, marker) if rc == 0 else None
    return None if screens is None else (panes, screens)


async def _poll_remote_agents(host: TmuxHost) -> None:
    agents = _agent_host(host.name)
    started = agents.checked_at
    try:
        found = await _read_remote_agents(host)
    except Exception as exc:
        log.warning('agent status poll of %s failed: %s', host.name, type(exc).__name__)
        return
    # Dropped if the control client moved to this host meanwhile and has
    # looked at it since: its look is the newer one.
    if found is None or host.name == _active_host() or agents.checked_at != started:
        return
    agents.update(*found, set(), time.monotonic())
    _send_agent_status()


def _agent_typed(pane: str) -> None:
    # Sent at once, not at the next look: the check goes as the key is typed.
    agents = _agent_hosts.get(_active_host())
    if agents is not None and agents.typed(pane):
        _send_agent_status()


def _agent_status_message() -> str:
    """Every host's agents, each entry with its host. Another host's go once
    it is unreachable or no longer looked at, rather than shown stale."""
    active, now = _active_host(), time.monotonic()
    panes = []
    for name in HOSTS:
        agents = _agent_hosts.get(name)
        if agents is None:
            continue
        if name != active and (not DIRECTORY.status[name].reachable
                               or now - agents.checked_at > AGENT_REMOTE_STALE):
            continue
        panes += [{'host': name, **e} for e in agents.entries]
    return json.dumps({'type': 'agent_status', 'panes': panes})


def _send_agent_status() -> None:
    # Sends only when something changed, so a quiet screen costs no traffic.
    global _agent_status_msg
    data = _agent_status_message()
    if data == _agent_status_msg:
        return
    _agent_status_msg = data
    for client in list(_clients):
        client.enqueue(data)


async def _agent_status_loop() -> None:
    while True:
        await asyncio.sleep(AGENT_STATUS_INTERVAL)
        # A control client that is down or reconnecting is left alone: a
        # command sent now would only start another attempt.
        if not tmux._alive():
            continue
        try:
            if not await _poll_agent_status():
                continue
        except Exception as exc:
            log.warning('agent status poll failed: %s', type(exc).__name__)
            continue
        _send_agent_status()


async def _agent_remote_loop() -> None:
    # Only hosts the directory found reachable on its last check, so this
    # never starts a sign-in nor waits on a dead host; one look at a time
    # per host, each on its own, so a slow host delays nobody else.
    while True:
        await asyncio.sleep(AGENT_REMOTE_INTERVAL)
        if not _clients:
            continue
        active = _active_host()
        for name, host in HOSTS.items():
            task = _agent_remote_polls.get(name)
            if (name == active or not DIRECTORY.status[name].reachable
                    or (task is not None and not task.done())):
                continue
            _agent_remote_polls[name] = asyncio.ensure_future(_poll_remote_agents(host))
        # Drops the hosts that went unreachable or stale.
        _send_agent_status()


async def _refresh_hosts_loop() -> None:
    # Keeps the other hosts' session lists current while anyone is looking.
    # Unreachable hosts back off on their own (HostDirectory._due).
    while True:
        await asyncio.sleep(tmux_hosts.REACHABLE_TTL)
        if _clients and len(HOSTS) > 1:
            with contextlib.suppress(Exception):
                await DIRECTORY.refresh_all()


if __name__ == '__main__':
    asyncio.run(main())

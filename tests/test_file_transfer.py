"""Uploads and downloads between the browser and a host: the host-side
scripts run for real (local sh, in a temporary folder), and the browser is a
fake that records what it is sent and plays its side of the window."""
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('WEB_TMUX_ALLOWED_ORIGINS', 'https://host.example.ts.net:8766')
os.environ.setdefault('WEB_TMUX_TAILSCALE_USERS', 'owner@example.com')

import server
from tmux_hosts import TmuxHost

REMOTE = TmuxHost('lan-box')


class _Tmux:
    host = server.LOCAL_HOST


class _Client:
    def __init__(self):
        self.sent, self.frames = [], []
        self.upload = self.download = None

    async def send(self, data):
        if isinstance(data, bytes):
            self.frames.append(data)
        else:
            self.sent.append(json.loads(data))

    def of_type(self, kind):
        return [m for m in self.sent if m['type'] == kind]


async def until(predicate, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        if loop.time() > end:
            raise AssertionError('timed out waiting')
        await asyncio.sleep(0.005)


def frame(tid, data):
    return tid.to_bytes(4, 'big') + data


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        patcher = patch.multiple(server, tmux=_Tmux(),
                                 HOSTS={'local': server.LOCAL_HOST, 'lan-box': REMOTE})
        patcher.start()
        self.addCleanup(patcher.stop)

    def path(self, name):
        return os.path.join(self.dir, name)

    def write(self, name, data):
        with open(self.path(name), 'wb') as fh:
            fh.write(data)
        return self.path(name)

    def leftovers(self):
        return [n for n in os.listdir(self.dir) if n.startswith('.web-tmux-upload.')]


_SCRIPT_TOOLS = ('sh', 'mktemp', 'head', 'wc', 'chmod', 'rm', 'rmdir')


def tool_path(test, ln=None, perl=None):
    """A PATH holding only what _UPLOAD_FILE runs, with `ln` and `perl` as
    given: a shell script body, or None for the real one (if any)."""
    bin_dir = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, bin_dir, True)
    for tool, body in [(t, None) for t in _SCRIPT_TOOLS] + [('ln', ln), ('perl', perl)]:
        real = shutil.which(tool)
        if body is not None:
            with open(os.path.join(bin_dir, tool), 'w') as fh:
                fh.write(f'#!/bin/sh\n{body.replace("REAL", real or "false")}\n')
            os.chmod(os.path.join(bin_dir, tool), 0o755)
        elif real:
            os.symlink(real, os.path.join(bin_dir, tool))
    return bin_dir


# Like BusyBox's: ln -T works, but "ln -T --help" fails.
LN_BUSYBOX = 'for a; do [ "$a" = --help ] && exit 1; done; exec REAL "$@"'
# Like BSD's: no -T at all.
LN_NO_T = 'for a; do [ "$a" = -T ] && exit 1; done; exec REAL "$@"'
FAILS = 'exit 1'   # a link(2) the file system refuses, say
MISSING = 'exit 127'


class UploadScriptTest(_Base):
    """_UPLOAD_FILE on its own, fed the way the server feeds it."""

    def upload(self, name, data, size=None, folder=None, path=None):
        stem, ext = server._name_parts(name)
        size = len(data) if size is None else size
        head = '\n'.join((folder or self.dir, name, stem, ext, str(size))) + '\n'
        env = None if path is None else {**os.environ, 'PATH': path}
        with subprocess.Popen(['/bin/sh', '-c', server._UPLOAD_FILE], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env) as proc:
            proc.stdin.write(head.encode() + data)
            proc.stdin.flush()
            ready = b''
            if len(data) == size:
                ready = proc.stdout.readline()
                if ready == b'R\n' and proc.stdout.readline() == b'W\n':
                    proc.stdin.write(b'C\n')
            out, _ = proc.communicate(timeout=5)
            return proc.returncode, (ready + out).decode()

    def test_saves_the_file(self):
        self.assertEqual(self.upload('a.txt', b'hello'), (0, 'R\na.txt\n'))
        with open(self.path('a.txt'), 'rb') as fh:
            self.assertEqual(fh.read(), b'hello')
        self.assertEqual(self.leftovers(), [])

    def test_a_taken_name_gets_a_number_and_nothing_is_overwritten(self):
        self.write('a.txt', b'original')
        self.assertEqual(self.upload('a.txt', b'one'), (0, 'R\na (1).txt\n'))
        self.assertEqual(self.upload('a.txt', b'two'), (0, 'R\na (2).txt\n'))
        with open(self.path('a.txt'), 'rb') as fh:
            self.assertEqual(fh.read(), b'original')
        with open(self.path('a (2).txt'), 'rb') as fh:
            self.assertEqual(fh.read(), b'two')

    def test_long_names_are_shortened_only_when_the_original_is_taken(self):
        for name in ('a' * 251 + '.txt', '文' * 83 + 'ab.txt', '名.' + '語' * 83 + 'ab'):
            with self.subTest(name=name):
                self.assertEqual(len(name.encode()), server.MAX_FILE_NAME_BYTES)
                self.assertEqual(self.upload(name, b'original'), (0, f'R\n{name}\n'))
                rc, output = self.upload(name, b'new')
                self.assertEqual(rc, 0)
                saved = output.splitlines()[-1]
                self.assertIn(' (1).', saved)
                self.assertLessEqual(len(saved.encode()), server.MAX_FILE_NAME_BYTES)
                self.assertNotIn('\ufffd', saved)
                if name.endswith('.txt'):
                    self.assertTrue(saved.endswith('.txt'))
                rc, output = self.upload(name, b'newer')
                self.assertEqual(rc, 0)
                self.assertEqual(output.splitlines()[-1], saved.replace(' (1).', ' (2).'))
                with open(self.path(name), 'rb') as fh:
                    self.assertEqual(fh.read(), b'original')
                with open(self.path(saved), 'rb') as fh:
                    self.assertEqual(fh.read(), b'new')

    def test_a_dangling_symlink_counts_as_taken(self):
        os.symlink('nowhere', self.path('x'))
        self.assertEqual(self.upload('x', b'data'), (0, 'R\nx (1)\n'))
        self.assertTrue(os.path.islink(self.path('x')))

    def test_directory_counts_as_taken(self):
        os.mkdir(self.path('report.txt'))
        self.assertEqual(self.upload('report.txt', b'data'), (0, 'R\nreport (1).txt\n'))
        self.assertEqual(os.listdir(self.path('report.txt')), [])

    def test_dotfiles_and_awkward_names(self):
        self.assertEqual(self.upload('.bashrc', b''), (0, 'R\n.bashrc\n'))
        self.assertEqual(self.upload('.bashrc', b'x'), (0, 'R\n.bashrc (1)\n'))
        name = "-n $(id) `x` 'q' 名前.tar.gz"
        self.assertEqual(self.upload(name, b'z'), (0, f'R\n{name}\n'))
        self.assertTrue(os.path.isfile(self.path(name)))

    def test_ln_t_that_fails_help_still_publishes(self):
        path = tool_path(self, ln=LN_BUSYBOX, perl=MISSING)
        self.write('a.txt', b'original')
        os.mkdir(self.path('a (1).txt'))
        self.assertEqual(self.upload('a.txt', b'new', path=path), (0, 'R\na (2).txt\n'))
        with open(self.path('a.txt'), 'rb') as fh:
            self.assertEqual(fh.read(), b'original')
        self.assertEqual(os.listdir(self.path('a (1).txt')), [])
        self.assertEqual(self.leftovers(), [])

    @unittest.skipUnless(shutil.which('perl'), 'no perl here')
    def test_perl_publishes_when_ln_has_no_t(self):
        path = tool_path(self, ln=LN_NO_T)
        self.write('a.txt', b'original')
        os.mkdir(self.path('a (1).txt'))
        os.symlink('nowhere', self.path('a (2).txt'))
        self.assertEqual(self.upload('a.txt', b'new', path=path), (0, 'R\na (3).txt\n'))
        with open(self.path('a (3).txt'), 'rb') as fh:
            self.assertEqual(fh.read(), b'new')
        self.assertEqual(os.listdir(self.path('a (1).txt')), [])
        self.assertEqual(self.leftovers(), [])

    def test_no_way_to_link_is_refused_before_any_byte(self):
        cases = {
            'no hard links': tool_path(self, ln=FAILS, perl=FAILS),
            'no ln -T, no perl': tool_path(self, ln=LN_NO_T, perl=MISSING),
        }
        for label, path in cases.items():
            with self.subTest(label):
                # No "R": the browser is never asked for the bytes.
                self.assertEqual(self.upload('a.txt', b'x', path=path), (19, ''))
                self.assertEqual(os.listdir(self.dir), [])

    @unittest.skipUnless(shutil.which('busybox'), 'no busybox here')
    def test_busybox_alone(self):
        bin_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bin_dir, True)
        for tool in (*_SCRIPT_TOOLS, 'ln'):
            os.symlink(shutil.which('busybox'), os.path.join(bin_dir, tool))
        self.write('a.txt', b'original')
        self.assertEqual(self.upload('a.txt', b'new', path=bin_dir), (0, 'R\na (1).txt\n'))
        self.assertEqual(self.leftovers(), [])

    def test_a_short_upload_leaves_nothing_behind(self):
        self.assertEqual(self.upload('short.bin', b'abc', size=10), (16, 'R\n'))
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_mode_follows_the_umask(self):
        old = os.umask(0o022)
        try:
            self.upload('m.txt', b'x')
        finally:
            os.umask(old)
        self.assertEqual(os.stat(self.path('m.txt')).st_mode & 0o777, 0o644)

    def test_folder_errors(self):
        self.assertEqual(self.upload('x', b'1', folder=self.path('gone'))[0], 10)
        self.write('file', b'')
        self.assertEqual(self.upload('x', b'1', folder=self.path('file'))[0], 11)

    @unittest.skipIf(os.geteuid() == 0, 'root can write anywhere')
    def test_a_read_only_folder_is_refused(self):
        os.mkdir(self.path('ro'), 0o555)
        self.assertEqual(self.upload('x', b'1', folder=self.path('ro'))[0], 12)


class NameTest(unittest.TestCase):
    def test_name_parts(self):
        cases = {
            'report.pdf': ('report', '.pdf'), 'a.tar.gz': ('a.tar', '.gz'),
            '.bashrc': ('.bashrc', ''), 'Makefile': ('Makefile', ''), 'x.': ('x', '.'),
        }
        for name, parts in cases.items():
            with self.subTest(name=name):
                self.assertEqual(server._name_parts(name), parts)

    def test_file_name(self):
        for bad in ('', '.', '..', 'a/b', 'a\nb', 'a\0b', 'x' * 256, '\udc80', 5, None):
            with self.subTest(name=bad):
                self.assertEqual(server._file_name(bad), '')
        for good in ('a', '..a', 'x' * 255, '名前 (1).txt'):
            with self.subTest(name=good):
                self.assertEqual(server._file_name(good), good)


class ValidationTest(unittest.TestCase):
    def check(self, **msg):
        return server._validated_message(json.dumps(msg))

    def test_accepts_well_formed_messages(self):
        self.check(type='upload_start', id=1, host='local', dir='/tmp', name='a', size=0)
        self.check(type='download_start', id=1, host='local', path='/tmp/a')
        self.check(type='download_ack', id=1, received=10)
        self.check(type='transfer_cancel', id=1)

    def test_rejects_malformed_ones(self):
        bad = [
            dict(type='upload_start', id=1, host='local', dir='/tmp', name='a'),
            dict(type='upload_start', id=1, host='local', dir='/tmp', name='a', size=-1),
            dict(type='upload_start', id=1, host='local', dir='/tmp', name='a', size=True),
            dict(type='upload_start', id=1, host='local', dir=5, name='a', size=1),
            dict(type='upload_start', id=1, host='elsewhere', dir='/', name='a', size=1),
            dict(type='download_start', id=True, host='local', path='/a'),
            dict(type='download_start', id=2 ** 31, host='local', path='/a'),
            dict(type='download_ack', id=1, received=-1),
            dict(type='transfer_cancel', id='1'),
            dict(type='transfer_cancel', id=1, extra=1),
        ]
        for msg in bad:
            with self.subTest(msg=msg):
                with self.assertRaises(server.PolicyViolation):
                    self.check(**msg)

    def test_binary_frames_never_pass_as_messages(self):
        with self.assertRaises(server.PolicyViolation):
            server._validated_message(b'\0\0\0\1data')


class UploadTest(_Base):
    def start(self, client, name='up.bin', size=0, **extra):
        msg = {'type': 'upload_start', 'id': 7, 'host': 'local', 'dir': self.dir,
               'name': name, 'size': size, **extra}
        return server._start_upload(client, msg)

    async def send_all(self, client, data, tid=7):
        """The browser's side: send within the window, as acks come in."""
        await until(lambda: client.of_type('upload_ready') or client.of_type('transfer_error'))
        offset = 0
        while offset < len(data):
            acked = max([m['received'] for m in client.of_type('upload_ack')] or [0])
            chunk = data[offset:offset + server.TRANSFER_CHUNK]
            if offset + len(chunk) - acked > server.TRANSFER_WINDOW:
                await asyncio.sleep(0.002)
                continue
            self.assertTrue(server._on_upload_chunk(client, frame(tid, chunk)))
            offset += len(chunk)
            await asyncio.sleep(0)

    def test_a_large_upload_arrives_whole(self):
        data = os.urandom(3 * server.TRANSFER_WINDOW + 12345)

        async def scenario():
            client = _Client()
            task = self.start(client, size=len(data))
            await self.send_all(client, data)
            await task
            return client
        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1], {'type': 'upload_done', 'id': 7, 'name': 'up.bin',
                                           'path': self.path('up.bin')})
        with open(self.path('up.bin'), 'rb') as fh:
            self.assertEqual(fh.read(), data)
        self.assertIsNone(client.upload)
        acks = [m['received'] for m in client.of_type('upload_ack')]
        self.assertEqual(acks, sorted(acks))
        self.assertEqual(acks[-1], len(data))

    def test_an_empty_file(self):
        async def scenario():
            client = _Client()
            await self.start(client, name='empty')
            return client
        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1]['type'], 'upload_done')
        self.assertEqual(os.path.getsize(self.path('empty')), 0)

    def test_a_taken_name_is_reported(self):
        self.write('up.bin', b'old')

        async def scenario():
            client = _Client()
            task = self.start(client, size=3)
            await self.send_all(client, b'new')
            await task
            return client
        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1]['name'], 'up (1).bin')

    def test_cancel_leaves_nothing_behind(self):
        async def scenario():
            client = _Client()
            task = self.start(client, size=10 * server.TRANSFER_CHUNK)
            await until(lambda: client.of_type('upload_ready'))
            server._on_upload_chunk(client, frame(7, b'x' * server.TRANSFER_CHUNK))
            server._cancel_transfer(client, 7)
            # A frame still on its way when the cancel went out is dropped.
            self.assertFalse(server._on_upload_chunk(client, frame(7, b'late')))
            await task
            return client
        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1], {'type': 'transfer_error', 'id': 7, 'code': 'cancelled'})
        self.assertEqual(os.listdir(self.dir), [])

    def test_cancel_with_the_entire_file_queued(self):
        async def scenario():
            client = _Client()
            task = self.start(client, size=3)
            await until(lambda: client.of_type('upload_ready'))
            self.assertTrue(server._on_upload_chunk(client, frame(7, b'all')))
            server._cancel_transfer(client, 7)
            await task
            return client

        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1]['code'], 'cancelled')
        self.assertEqual(os.listdir(self.dir), [])

    def test_cancel_after_all_bytes_written_before_commit(self):
        class CancellingClient(_Client):
            async def send(self, data):
                await super().send(data)
                if self.sent[-1]['type'] == 'upload_ack':
                    server._cancel_transfer(self, 7)

        async def scenario():
            client = CancellingClient()
            task = self.start(client, size=3)
            await self.send_all(client, b'all')
            await task
            return client

        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1]['code'], 'cancelled')
        self.assertEqual(os.listdir(self.dir), [])

    def test_cancel_after_commit_reports_the_saved_file(self):
        async def scenario():
            client = _Client()
            finish = server._finish_process

            async def cancel_after_publish(proc):
                server._cancel_transfer(client, 7)
                return await finish(proc)

            with patch.object(server, '_finish_process', cancel_after_publish):
                await self.start(client, size=0)
            return client

        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1]['type'], 'upload_done')
        self.assertTrue(os.path.isfile(self.path('up.bin')))

    def test_a_folder_with_no_hard_links_fails_before_the_browser_sends(self):
        path = tool_path(self, ln=FAILS, perl=FAILS)

        async def scenario():
            client = _Client()
            with patch.dict(os.environ, {'PATH': path}):
                await self.start(client, size=100)
            return client

        client = asyncio.run(scenario())
        self.assertEqual(client.of_type('upload_ready'), [])
        self.assertEqual(client.sent[-1], {'type': 'transfer_error', 'id': 7,
                                           'code': 'no_hard_links'})
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_browser_going_away_stops_it(self):
        async def scenario():
            client = _Client()
            task = self.start(client, size=100)
            await until(lambda: client.of_type('upload_ready'))
            server._stop_transfers(client)
            await task
        asyncio.run(scenario())
        self.assertEqual(os.listdir(self.dir), [])

    def test_a_stalled_upload_ends(self):
        async def scenario():
            client = _Client()
            with patch.object(server, 'TRANSFER_IDLE_TIMEOUT', 0.2):
                await self.start(client, size=100)
            return client
        client = asyncio.run(scenario())
        self.assertEqual(client.sent[-1]['code'], 'stalled')
        self.assertEqual(os.listdir(self.dir), [])

    def test_frames_past_the_window_or_the_size_close_the_socket(self):
        async def scenario():
            client = _Client()
            task = self.start(client, size=server.TRANSFER_WINDOW + server.TRANSFER_CHUNK)
            await until(lambda: client.of_type('upload_ready'))
            upload = client.upload
            upload.acked = 0
            # Hold the host's side back, so nothing is acknowledged meanwhile.
            with self.assertRaisesRegex(server.PolicyViolation, 'invalid upload chunk size'):
                server._on_upload_chunk(client, frame(7, b'x' * 11))
            upload.received = server.TRANSFER_WINDOW // server.TRANSFER_CHUNK * server.TRANSFER_CHUNK
            with self.assertRaisesRegex(server.PolicyViolation, 'upload past its window'):
                server._on_upload_chunk(client, frame(7, b'x' * server.TRANSFER_CHUNK))
            upload.received = upload.size
            with self.assertRaisesRegex(server.PolicyViolation, 'invalid upload chunk size'):
                server._on_upload_chunk(client, frame(7, b'x'))
            with self.assertRaises(server.PolicyViolation):
                server._on_upload_chunk(client, frame(7, b''))
            with self.assertRaises(server.PolicyViolation):
                server._on_upload_chunk(client, b'\0\0')
            server._cancel_transfer(client, 7)
            await task
        asyncio.run(scenario())

    def test_frames_for_no_upload_are_dropped(self):
        client = _Client()
        self.assertFalse(server._on_upload_chunk(client, frame(3, b'data')))

    def test_refusals(self):
        cases = [
            ({'host': 'lan-box'}, 'host_changed'),
            ({'dir': 'relative'}, 'invalid_path'),
            ({'name': '../x'}, 'invalid_name'),
            ({'size': server.TRANSFER_LIMIT + 1}, 'too_large'),
            ({'dir': self.path('gone')}, 'not_found'),
        ]
        for extra, code in cases:
            with self.subTest(code=code):
                async def scenario():
                    client = _Client()
                    await self.start(client, **extra)
                    return client
                client = asyncio.run(scenario())
                self.assertEqual(client.sent, [{'type': 'transfer_error', 'id': 7, 'code': code}])

    def test_one_upload_at_a_time(self):
        async def scenario():
            client = _Client()
            client.upload = object()
            await self.start(client)
            return client
        self.assertEqual(asyncio.run(scenario()).sent[0]['code'], 'busy')


class DownloadTest(_Base):
    def start(self, client, path):
        return server._start_download(
            client, {'type': 'download_start', 'id': 9, 'host': 'local', 'path': path})

    def test_a_large_download_arrives_whole_within_the_window(self):
        data = os.urandom(3 * server.TRANSFER_WINDOW + 777)
        path = self.write('big.bin', data)

        async def scenario():
            client = _Client()
            task = self.start(client, path)
            received = 0
            peak = 0
            while not task.done() or len(client.frames):
                if client.frames:
                    f = client.frames.pop(0)
                    self.assertEqual(f[:4], (9).to_bytes(4, 'big'))
                    chunks.append(f[4:])
                    received += len(f) - 4
                    peak = max(peak, client.download.sent - client.download.acked
                               if client.download else 0)
                    # Ack every few chunks, as the browser does.
                    if len(chunks) % 4 == 0 or received == len(data):
                        server._on_download_ack(client, {'id': 9, 'received': received})
                await asyncio.sleep(0)
            await task
            return client, peak
        chunks = []
        client, peak = asyncio.run(scenario())
        self.assertEqual(b''.join(chunks), data)
        self.assertEqual(client.sent[0], {'type': 'download_ready', 'id': 9,
                                          'size': len(data), 'name': 'big.bin'})
        self.assertEqual(client.sent[-1], {'type': 'download_done', 'id': 9, 'size': len(data)})
        self.assertLessEqual(peak, server.TRANSFER_WINDOW)
        self.assertIsNone(client.download)

    def test_it_waits_for_acks_and_can_be_cancelled(self):
        path = self.write('big.bin', b'x' * (3 * server.TRANSFER_WINDOW))

        async def scenario():
            client = _Client()
            task = self.start(client, path)
            # Full: the next chunk would not fit. Pipe reads may come short.
            full = server.TRANSFER_WINDOW - server.TRANSFER_CHUNK
            await until(lambda: sum(len(f) - 4 for f in client.frames) > full)
            await asyncio.sleep(0.1)
            sent = sum(len(f) - 4 for f in client.frames)
            server._cancel_transfer(client, 9)
            await asyncio.wait_for(task, 3)
            return client, sent
        client, sent = asyncio.run(scenario())
        self.assertGreater(sent, server.TRANSFER_WINDOW - server.TRANSFER_CHUNK)
        self.assertLessEqual(sent, server.TRANSFER_WINDOW)
        self.assertEqual(client.sent[-1], {'type': 'transfer_error', 'id': 9, 'code': 'cancelled'})

    def test_an_empty_file(self):
        path = self.write('empty', b'')

        async def scenario():
            client = _Client()
            await self.start(client, path)
            return client
        client = asyncio.run(scenario())
        self.assertEqual([m['type'] for m in client.sent], ['download_ready', 'download_done'])
        self.assertEqual(client.frames, [])

    def test_errors(self):
        os.mkdir(self.path('sub'))
        os.mkfifo(self.path('fifo'))
        cases = {
            self.path('gone'): 'not_found',
            self.path('sub'): 'is_directory',
            self.path('fifo'): 'not_regular',
            'relative': 'invalid_path',
        }
        for path, code in cases.items():
            with self.subTest(code=code):
                async def scenario():
                    client = _Client()
                    await self.start(client, path)
                    return client
                client = asyncio.run(scenario())
                self.assertEqual(client.sent, [{'type': 'transfer_error', 'id': 9, 'code': code}])

    def test_over_the_limit_is_refused_with_its_size(self):
        path = self.write('f', b'12345')

        async def scenario():
            client = _Client()
            script = server._DOWNLOAD_FILE.replace(str(server.TRANSFER_LIMIT), '4')
            with patch.multiple(server, _DOWNLOAD_FILE=script, TRANSFER_LIMIT=4):
                await self.start(client, path)
            return client
        client = asyncio.run(scenario())
        self.assertEqual(client.sent, [{'type': 'transfer_error', 'id': 9,
                                        'code': 'too_large', 'size': 5}])

    def test_acks_that_do_not_move_it_on_cost_a_token(self):
        client = _Client()
        download = client.download = server._Download(9, server.LOCAL_HOST)
        download.sent = 3 * server.TRANSFER_CHUNK
        self.assertTrue(server._on_download_ack(client, {'id': 9, 'received': server.TRANSFER_CHUNK}))
        self.assertFalse(server._on_download_ack(client, {'id': 9, 'received': server.TRANSFER_CHUNK}))
        self.assertFalse(server._on_download_ack(client, {'id': 9, 'received': server.TRANSFER_CHUNK + 1}))
        self.assertFalse(server._on_download_ack(client, {'id': 9, 'received': download.sent + 1}))
        self.assertFalse(server._on_download_ack(client, {'id': 8, 'received': download.sent}))
        self.assertTrue(server._on_download_ack(client, {'id': 9, 'received': download.sent}))


if __name__ == '__main__':
    unittest.main()

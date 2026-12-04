"""Exercise the viewer's request lifecycle using its actual JavaScript.

Run with Node.js or GJS (SpiderMonkey); no browser or live server is needed.
"""
from pathlib import Path
import shutil
import subprocess
import unittest


APP = (Path(__file__).resolve().parent.parent / 'static/app.js').read_text()
JS = shutil.which('node') or shutil.which('nodejs') or shutil.which('gjs')


def function(name):
    start = APP.index(f'function {name}(')
    return APP[start:APP.index('\n}', start) + 2]


@unittest.skipUnless(JS, 'requires Node.js or GJS')
class FileViewerTest(unittest.TestCase):
    def run_js(self, scenario):
        declarations = APP[APP.index('const _files = {'):APP.index('function nextFileId()')]
        functions = '\n'.join(function(name) for name in (
            'nextFileId', 'joinPath', 'parentPath', 'documentPath',
            'sendFileRequest', 'requestFileDir', 'requestFile', 'reloadFileView',
            'fileReplyWanted', 'onFileContent', 'onMdImageReply', 'resetMdImages',
            'backToFileDir', 'onInit',
        ))
        harness = """
const assert = (ok) => { if (!ok) throw new Error('assertion failed'); };
const equal = (a, b) => assert(JSON.stringify(a) === JSON.stringify(b));
const loadFilesShowHidden = () => false;
const IMAGE_FILE_RE = /\\.(png|svg)$/i;
let currentHost = 'local', currentGen = 5, activePaneId = '%3';
let currentSession, _sessionNote, _editingWindowId, _confirmDeleteWindow;
const sent = [];
const wsSendType = (type, extra) => { sent.push({type, ...extra}); return true; };
const wsSend = () => true;
const document = {getElementById: () => ({})};
const b64ToUint8 = () => new Uint8Array();
const renderFileView = () => {};
const showFileNote = () => {};
const destroyAllPanes = () => {}, resetResizeCache = () => {};
const dropHostAuthPrompts = () => {}, updateSessions = () => {};
const renderWindowList = () => {}, renderPaneList = () => {};
const updateCurrentWindow = () => {}, applyLayout = () => {};
const scheduleSnapshotRefresh = () => {};
"""
        code = harness + declarations + functions + """
_files.open = true;
_files.host = 'local';
_files.dir = '/work';
_files.entries = [{name: 'README.md', kind: 'f'}];
_files.file = {path: '/work/README.md'};
""" + scenario
        flag = '-c' if Path(JS).name == 'gjs' else '-e'
        result = subprocess.run([JS, flag, code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reload_clears_both_successful_and_failed_images(self):
        self.run_js("""
_mdImages.doc = _files.file.path;
_mdImages.cache.set('/work/plot.png', {src: 'old image'});
_mdImages.cache.set('/work/missing.png', {error: 'not found'});
_mdImages.count = 1;
_mdImages.bytes = 100;
reloadFileView();
onFileContent({id: _files.reqId, host: 'local', path: '/work/README.md', size: 0});
equal(_mdImages.cache.size, 0);
equal(_mdImages.count, 0);
equal(_mdImages.bytes, 0);
""")

    def test_redraw_keeps_images(self):
        self.run_js("""
_mdImages.doc = _files.file.path;
_mdImages.cache.set('/work/plot.png', {src: 'cached image'});
resetMdImages(_files.file.path);
equal(_mdImages.cache.get('/work/plot.png').src, 'cached image');
""")

    def test_back_ignores_delayed_file_response(self):
        self.run_js("""
requestFile('/work/other.md');
const oldId = _files.reqId;
backToFileDir();
equal(_files.pending, null);
onFileContent({id: oldId, host: 'local', path: '/work/other.md', size: 0});
equal(_files.file, null);
""")

    def test_back_requests_directory_when_no_listing_is_cached(self):
        self.run_js("""
_files.entries = null;
requestFile('/work/other.md');
const oldId = _files.reqId;
backToFileDir();
equal(sent[sent.length - 1].type, 'list_dir');
equal(sent[sent.length - 1].path, '/work');
assert(_files.reqId !== oldId);
""")

    def test_reconnect_retries_pending_navigation(self):
        for request in (
            "requestFile('/work/other.md')",
            "requestFileDir('/another')",
            "requestFileDir('', '%7')",
        ):
            with self.subTest(request=request):
                self.run_js(request + ";" + """
const before = {...sent[sent.length - 1]};
onInit({session: 'dev'});
const after = {...sent[sent.length - 1]};
assert(after.id !== before.id);
delete before.id;
delete after.id;
equal(after, before);
""")

    def test_document_paths_preserve_host_symlink_resolution(self):
        self.run_js("""
equal(documentPath('link/../plot.png', '/work/README.md'), '/work/link/../plot.png');
equal(documentPath('../notes.md#heading', '/work/link/README.md'), '/work/link/../notes.md');
equal(documentPath('/other/link/../plot%20one.png?raw=1', '/work/README.md'),
      '/other/link/../plot one.png');
equal(documentPath('#heading', '/work/README.md'), '');
""")


@unittest.skipUnless(JS, 'requires Node.js or GJS')
class WindowListTest(unittest.TestCase):
    def test_same_index_in_new_session_does_not_inherit_confirmation(self):
        code = """
let _windowListLatest, _editingWindowId = null, _confirmDeleteWindow = null;
let currentHost = 'local', currentGen = 0;
const sent = [];
const wsSend = (type, target) => sent.push({type, ...target});
const node = () => ({
  dataset: {}, classList: {add() {}}, children: [],
  appendChild(child) { this.children.push(child); },
  addEventListener() {},
});
const list = node();
Object.defineProperty(list, 'innerHTML', {set() { this.children = []; }});
const document = {getElementById: () => list, createElement: node};
const keepInlineEditor = () => false;
const applyAgentStatus = () => {}, focusInlineEditor = () => {};
const escHtml = (text) => text;
const buildDeleteButton = (label, click) => ({click});
const buildRenameButton = () => ({});
const buildInlineConfirm = (opts) => opts;
""" + function('renderWindowList') + """
const first = [{id: '@1', index: 0, name: 'first'}, {id: '@2', index: 1, name: 'second'}];
renderWindowList(first);
list.children[0].children[0].click();
const oldConfirm = list.children[0].children[0].onConfirm;

renderWindowList([{id: '@3', index: 0, name: 'other'}, {id: '@4', index: 1, name: 'spare'}]);
if (_confirmDeleteWindow !== null || list.children[0].children[0].onConfirm) {
  throw new Error('The old confirmation moved to the new window.');
}
oldConfirm();
if (sent[0]?.window !== '@1' || sent[0]?.host !== 'local' || sent[0]?.gen !== 0) {
  throw new Error('The confirmation lost its original target.');
}
"""
        flag = '-c' if Path(JS).name == 'gjs' else '-e'
        result = subprocess.run([JS, flag, code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


@unittest.skipUnless(JS, 'requires Node.js or GJS')
class FileTransferJsTest(unittest.TestCase):
    """The browser's side of uploads and downloads (see "File transfers" in
    app.js), against a fake socket."""

    def run_js(self, scenario):
        start = APP.index('const TRANSFER_LIMIT')
        section = APP[start:APP.index("document.getElementById('file-upload')", start)]
        helpers = '\n'.join(function(name) for name in (
            'nextFileId', 'joinPath', 'baseName', 'formatFileSize'))
        harness = """
const out = typeof print === 'function' ? print : console.log;
const assert = (ok, what) => { if (!ok) throw new Error('assertion failed: ' + (what || '')); };
const equal = (a, b) => assert(JSON.stringify(a) === JSON.stringify(b),
                               JSON.stringify(a) + ' !== ' + JSON.stringify(b));
const FILE_ERRORS = {host_changed: 'The host changed.'};
const _files = {lastId: 0, open: false, host: 'local', dir: '/work', file: null, pending: null};
let currentHost = 'local';
const WebSocket = {OPEN: 1};
const sent = [], frames = [];
let ws = {readyState: 1, send: (data) => frames.push(data)};
const wsSend = (type, extra) => { sent.push({type, ...extra}); return true; };
const wsSendType = wsSend;
const requestAnimationFrame = () => {};
const Blob = class { constructor(parts) { this.parts = parts; } };
const requestFileDir = (dir) => sent.push({type: 'list_dir', path: dir});
let saved = null;
const saveBlobCalls = [];
const document = {getElementById: () => ({replaceChildren() {}, hidden: true})};
// Not the real Blob/File: just enough to slice and read.
const fakeFile = (name, size) => ({
  name, size,
  slice: (a, b) => ({ arrayBuffer: async () => new Uint8Array(b - a).fill(7).buffer }),
});
const flush = async () => { for (let i = 0; i < 50; i++) await null; };
const idOf = (frame) => new DataView(frame.buffer).getUint32(0);
"""
        code = harness + helpers + section + """
// No DOM here: rows are not drawn, and a finished download is just recorded.
renderTransfers = () => {};
saveBlob = (blob, name) => saveBlobCalls.push(name);
(async () => {
""" + scenario + """
})().then(() => out('PASS'), (e) => out('FAIL ' + e + '\\n' + e.stack));
"""
        flag = '-c' if Path(JS).name == 'gjs' else '-e'
        result = subprocess.run([JS, flag, code], capture_output=True, text=True, timeout=10)
        self.assertIn('PASS', result.stdout, result.stdout + result.stderr)

    def test_upload_stays_within_the_window(self):
        self.run_js("""
const size = 3 * TRANSFER_WINDOW;
_files.dir = '/work';
queueUploads([fakeFile('big.bin', size)]);
const start = sent.find((m) => m.type === 'upload_start');
equal([start.dir, start.name, start.size, start.host], ['/work', 'big.bin', size, 'local']);
onUploadReady({id: start.id});
await flush();
let bytes = frames.reduce((n, f) => n + f.length - 4, 0);
assert(bytes <= TRANSFER_WINDOW && bytes > TRANSFER_WINDOW - TRANSFER_CHUNK, 'window ' + bytes);
assert(frames.every((f) => idOf(f) === start.id), 'frame ids');
// Acks open the window again, until all of it is sent.
while (_transfers.upload && _transfers.upload.sent < size) {
  onUploadAck({id: start.id, received: _transfers.upload.sent});
  await flush();
}
bytes = frames.reduce((n, f) => n + f.length - 4, 0);
equal(bytes, size);
onUploadDone({id: start.id, name: 'big (1).bin', path: '/work/big (1).bin'});
equal(_transfers.upload, null);
equal(_transfers.list[0].state, 'done');
equal(_transfers.list[0].note, 'Saved as big (1).bin');
""")

    def test_uploads_go_one_at_a_time(self):
        self.run_js("""
queueUploads([fakeFile('a', 1), fakeFile('b', 1)]);
equal(sent.filter((m) => m.type === 'upload_start').map((m) => m.name), ['a']);
const first = sent[0];
onUploadReady({id: first.id});
await flush();
onUploadDone({id: first.id, name: 'a'});
equal(sent.filter((m) => m.type === 'upload_start').map((m) => m.name), ['a', 'b']);
""")

    def test_over_the_limit_never_starts(self):
        self.run_js("""
queueUploads([fakeFile('huge', TRANSFER_LIMIT + 1)]);
equal(sent, []);
equal(_transfers.list[0].state, 'failed');
""")

    def test_cancel_waits_for_the_server_before_the_next(self):
        self.run_js("""
queueUploads([fakeFile('a', 10), fakeFile('b', 10)]);
const first = sent[0];
cancelTransfer(_transfers.list[0]);
equal(sent[1], {type: 'transfer_cancel', id: first.id});
equal(sent.length, 2);   // b waits: the server still holds a's slot
onTransferError({id: first.id, code: 'cancelled'});
equal(_transfers.list[0].error, 'Cancelled.');
equal(sent[2].type, 'upload_start');
equal(sent[2].name, 'b');
""")

    def test_download_gathers_acks_and_saves(self):
        self.run_js("""
startDownload('/work/data.bin');
const start = sent[0];
equal([start.type, start.path], ['download_start', '/work/data.bin']);
const size = TRANSFER_ACK_EVERY * 2 + 5;
onDownloadReady({id: start.id, size, name: 'data.bin'});
const frame = (n) => {
  const f = new Uint8Array(4 + n);
  new DataView(f.buffer).setUint32(0, start.id);
  return f.buffer;
};
for (let left = size; left > 0; left -= TRANSFER_CHUNK) {
  onTransferFrame(frame(Math.min(left, TRANSFER_CHUNK)));
}
const acks = sent.filter((m) => m.type === 'download_ack').map((m) => m.received);
// One once a quarter MiB has come (in whole chunks), and one at the end.
equal(acks, [5 * TRANSFER_CHUNK, size]);
onDownloadDone({id: start.id, size});
equal(saveBlobCalls, ['data.bin']);
equal(_transfers.download, null);
""")

    def test_frames_of_another_download_are_ignored(self):
        self.run_js("""
startDownload('/work/a');
const id = sent[0].id;
onDownloadReady({id, size: 10, name: 'a'});
const f = new Uint8Array(14);
new DataView(f.buffer).setUint32(0, id + 1);
onTransferFrame(f.buffer);
equal(_transfers.download.received, 0);
""")

    def test_a_download_done_while_cancelling_frees_the_slot(self):
        self.run_js("""
startDownload('/work/a');
startDownload('/work/b');
const id = sent[0].id;
onDownloadReady({id, size: 0, name: 'a'});
cancelTransfer(_transfers.list[0]);
onDownloadDone({id, size: 0});
equal(_transfers.list[0].state, 'failed');
equal(sent.filter((m) => m.type === 'download_start').map((m) => m.path), ['/work/a', '/work/b']);
""")

    def test_a_dropped_socket_fails_what_was_under_way(self):
        self.run_js("""
queueUploads([fakeFile('a', 10)]);
startDownload('/work/b');
failTransfers('dropped');
equal(_transfers.list.map((t) => [t.state, t.error]), [['failed', 'dropped'], ['failed', 'dropped']]);
equal([_transfers.upload, _transfers.download], [null, null]);
""")

    def test_another_host_is_refused_before_it_starts(self):
        self.run_js("""
queueUploads([fakeFile('a', 10)]);
const first = sent[0];
_files.host = 'local';
currentHost = 'lan-box';
queueUploads([fakeFile('b', 10)]);
onUploadReady({id: first.id});
await flush();
onUploadAck({id: first.id, received: 10});
onUploadDone({id: first.id, name: 'a'});
equal(_transfers.list[1].state, 'failed');
equal(sent.filter((m) => m.type === 'upload_start').length, 1);
""")


@unittest.skipUnless(JS, 'requires Node.js or GJS')
class ConfirmTapTest(unittest.TestCase):
    """A download button asks "Save?" on the first tap (confirmTap)."""

    def run_js(self, scenario):
        start = APP.index('const CONFIRM_TAP_MS')
        section = APP[start:APP.index('function transferErrorText(', start)]
        harness = """
const out = typeof print === 'function' ? print : console.log;
const assert = (ok, what) => { if (!ok) throw new Error('assertion failed: ' + (what || '')); };
const equal = (a, b) => assert(JSON.stringify(a) === JSON.stringify(b),
                               JSON.stringify(a) + ' !== ' + JSON.stringify(b));
let now = 1000;
Date.now = () => now;
const timers = [];
const setTimeout = (fn) => { timers.push(fn); return timers.length; };
const clearTimeout = (id) => { timers[id - 1] = null; };
const button = (label, aria) => {
  const attrs = {'aria-label': aria}, classes = new Set();
  return {
    textContent: label, title: 'Download',
    getAttribute: (k) => attrs[k], setAttribute: (k, v) => { attrs[k] = v; },
    classList: {add: (c) => classes.add(c), remove: (c) => classes.delete(c),
                has: (c) => classes.has(c)},
  };
};
let runs = 0;
const action = () => { runs++; };
"""
        code = harness + section + scenario + "\nout('PASS');\n"
        flag = '-c' if Path(JS).name == 'gjs' else '-e'
        result = subprocess.run([JS, flag, code], capture_output=True, text=True, timeout=10)
        self.assertIn('PASS', result.stdout, result.stdout + result.stderr)

    def test_first_tap_asks_and_second_downloads(self):
        self.run_js("""
const b = button('↓', 'Download a.bin');
confirmTap(b, 'Save?', action);
equal([runs, b.textContent, b.getAttribute('aria-label')], [0, 'Save?', 'Confirm: Download a.bin']);
assert(b.classList.has('armed'));
now += 800;
confirmTap(b, 'Save?', action);
equal([runs, b.textContent, b.getAttribute('aria-label'), b.title], [1, '↓', 'Download a.bin', 'Download']);
assert(!b.classList.has('armed'));
""")

    def test_a_double_tap_is_not_a_yes(self):
        self.run_js("""
const b = button('↓', 'Download a.bin');
confirmTap(b, 'Save?', action);
now += 100;
confirmTap(b, 'Save?', action);
equal([runs, b.textContent], [0, 'Save?']);
now += 400;
confirmTap(b, 'Save?', action);
equal(runs, 1);
""")

    def test_it_goes_back_by_itself(self):
        self.run_js("""
const b = button('↓', 'Download a.bin');
confirmTap(b, 'Save?', action);
timers.forEach((fn) => fn && fn());
equal([b.textContent, _armedTap], ['↓', null]);
now += 800;
confirmTap(b, 'Save?', action);
equal([runs, b.textContent], [0, 'Save?']);   // a fresh question, not a yes
""")

    def test_another_button_takes_the_question_over(self):
        self.run_js("""
const a = button('↓', 'Download a'), b = button('↓', 'Download b');
confirmTap(a, 'Save?', action);
now += 800;
confirmTap(b, 'Save?', action);
equal([runs, a.textContent, b.textContent], [0, '↓', 'Save?']);
""")

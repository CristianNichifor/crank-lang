"""A worker TCP grant is affine and a timed transfer can resume in the caller."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from test_connected_stream import receive
from test_net_endpoints import bound
from tools.connected_stream import run


SOURCE = run.ROOT / 'tests/fixtures/wasm-worker-network.crk'
NODE = shutil.which('node')
BACKENDS = ('wasm', 'direct-wasm') if shutil.which('clang') and shutil.which('wasm-ld') else ('direct-wasm',)


def command(backend, peer, *grants, source=SOURCE, workers=2, stream=None):
    if stream is None:
        transport = ["--connect", peer]
    elif os.name == "nt":
        transport = ["--shared-socket", "nonblocking"]
    else:
        transport = ["--fd", str(stream.fileno())]
    return [sys.executable, run.ROOT / 'crank-stream', source, '--backend', backend,
            '--workers', str(workers), *transport, '--peer', peer, '--timeout', '60', *grants]


@contextmanager
def worker_host(cmd, *, cwd=None, env=None, stream=None):
    options = {}
    if stream is not None:
        options = dict(stdin=subprocess.PIPE) if os.name == 'nt' else dict(pass_fds=(stream.fileno(),))
    with subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as host:
        try:
            if stream is not None:
                if os.name == 'nt':
                    host.stdin.write(stream.share(host.pid))
                    host.stdin.close()
                    host.stdin = None
                # Only the launcher may retain the connected endpoint. A
                # leaked duplicate would prevent the peer from observing EOF.
                stream.close()
            yield host
        except Exception as exc:
            # Early EOF can mask an error raised by the guest launcher.
            try:
                _, err = host.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                host.kill()
                _, err = host.communicate()
            if err:
                exc.add_note(err.decode(errors='replace'))
            raise
        finally:
            if host.poll() is None:
                host.kill()


@unittest.skipUnless(NODE and sys.platform in ('linux', 'darwin', 'win32'), 'requires a supported Node host')
class WasmWorkerNetworkTests(unittest.TestCase):
    def test_batch_cannot_use_preconnected_grant(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                server, peer = bound(stack)
                server.listen(1)
                cmd = command(backend, peer, '--network', source=SOURCE.with_name('wasm-worker-batch.crk'))
                result = subprocess.run(cmd, capture_output=True, timeout=60)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'net.batch requires a batch grant', result.stderr)
                server.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    server.accept()

    def test_batch_moves_data_between_two_ordered_grants(self):
        for backend in BACKENDS:
            for mismatch in (False, True):
                with self.subTest(backend=backend, mismatch=mismatch), ExitStack() as stack:
                    first, a = bound(stack)
                    second, b = bound(stack)
                    for sock in (first, second):
                        sock.listen(1)
                        sock.settimeout(60)
                    source = Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'batch.crk'
                    fixture = SOURCE.with_name('wasm-worker-batch.crk').read_text()
                    source.write_text(fixture.replace('127.0.0.1:8001', a).replace(
                        '127.0.0.1:8002', a if mismatch else b))
                    cmd = [sys.executable, run.ROOT / 'crank-stream', source, '--backend', backend,
                           '--workers', '2', '--network', '--guest-dial', '--peer', a,
                           '--also-peer', b, '--timeout', '60']
                    with worker_host(cmd) as host:
                        with first.accept()[0] as client:
                            client.settimeout(60)
                            client.sendall(b'\x00\xff')
                            self.assertEqual(client.recv(1), b'')
                        if not mismatch:
                            with second.accept()[0] as client:
                                client.settimeout(60)
                                self.assertEqual(receive(client, 2), b'\x01\xfe')
                                self.assertEqual(client.recv(1), b'')
                        out, err = host.communicate(timeout=60)
                        if mismatch:
                            self.assertNotEqual(host.returncode, 0)
                            self.assertIn(b'differs from next grant', err)
                        else:
                            self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    for sock in (first, second):
                        sock.setblocking(False)
                        with self.assertRaises(BlockingIOError):
                            sock.accept()

    def test_deadline_reports_prefix_and_preserves_connection_and_sibling(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
                Path(folder, 'payload').write_bytes(b'f')
                server, peer = bound(stack)
                server.listen(1)
                server.settimeout(60)
                cmd = command(backend, peer, '--network', '--clock', '--read-file', 'payload')
                with worker_host(cmd, cwd=folder) as host:
                    with server.accept()[0] as client:
                        client.settimeout(60)
                        client.sendall(b'!ab')
                        # Hold the last two bytes until the timed worker
                        # receive reports its prefix and file sibling result.
                        self.assertEqual(receive(client, 3), b'abf')
                        client.sendall(b'cd')
                        client.shutdown(socket.SHUT_WR)
                        self.assertEqual(receive(client, 4), b'abcd')
                        self.assertEqual(client.recv(1), b'')
                    out, err = host.communicate(timeout=60)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))

    def test_file_read_rendezvous_while_network_read_is_stalled(self):
        self.check_rendezvous((b'p', b's', b'c'), handoff=False)

    def test_shared_socket_cancel_and_resume(self):
        if os.name == 'nt':
            self.assertEqual(set(BACKENDS), {'wasm', 'direct-wasm'})
        self.check_rendezvous((b'c',), handoff=True)

    def check_rendezvous(self, modes, *, handoff):
        for backend in BACKENDS:
            for mode in modes:
                parallel = mode != b's'
                with self.subTest(backend=backend, mode=mode), ExitStack() as stack:
                    folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                    (folder / 'payload').write_bytes(b'f')
                    trace = folder / 'transfers'
                    trace.touch()
                    probe = folder / 'observe.mjs'
                    probe.write_text("""
import fs from 'node:fs';
import {basename} from 'node:path';
import {threadId} from 'node:worker_threads';
import {syncBuiltinESMExports} from 'node:module';

const file = fs.statSync('payload', {bigint: true});
const {readSync, readdirSync} = fs;
const [prefixEnd, suffixEnd, blocked] = Buffer.from('bdw');
const pause = new Int32Array(new SharedArrayBuffer(4));
let announcedWait = false;
function announceWait() {
    if (announcedWait) return;
    const events = fs.readFileSync('transfers');
    if (events.includes(prefixEnd) && !events.includes(blocked)) {
        announcedWait = true;
        fs.appendFileSync('transfers', 'w');
    }
}
// The Windows relay checks its private readiness directory before reading
// fd 0. An empty poll after the prefix is the equivalent of POSIX EAGAIN.
if (process.platform === 'win32') {
    fs.readdirSync = function (path, ...args) {
        const entries = readdirSync(path, ...args);
        if (!entries.length && typeof path === 'string' && basename(path) === 'network-ready')
            announceWait();
        return entries;
    };
}
fs.readSync = function (fd, buffer, ...args) {
    const stat = fs.fstatSync(fd, {bigint: true});
    const payload = buffer.length && stat.isFile() && stat.dev === file.dev && stat.ino === file.ino;
    if (payload) {
        const end = Date.now() + 30000;
        while (!fs.readFileSync('transfers').includes(blocked)) {
            if (Date.now() >= end) throw new Error('network read did not block');
            Atomics.wait(pause, 0, 0, 5);
        }
    }
    let count;
    try {
        count = readSync(fd, buffer, ...args);
    } catch (error) {
        if (stat.isFIFO() && buffer.length === 2 && ['EAGAIN', 'EWOULDBLOCK'].includes(error.code))
            announceWait();
        throw error;
    }
    if (payload && count > 0) {
        fs.writeFileSync('lane-f', String(threadId));
        fs.appendFileSync('transfers', 'f');
    }
    const network = process.platform === 'win32' ? fd === 0 : stat.isFIFO();
    if (count > 0 && network && [prefixEnd, suffixEnd].includes(buffer[count - 1])) {
        fs.writeFileSync('lane-' + String.fromCharCode(buffer[count - 1]), String(threadId));
        fs.appendFileSync('transfers', Buffer.from([buffer[count - 1]]));
    }
    return count;
};
syncBuiltinESMExports();
""", encoding='utf-8')
                    env = dict(os.environ)
                    env['NODE_OPTIONS'] = f"{env.get('NODE_OPTIONS', '')} --import={probe.as_uri()}"
                    server, peer = bound(stack)
                    server.listen(1)
                    server.settimeout(60)
                    stream = None
                    if handoff:
                        stream = stack.enter_context(socket.create_connection(server.getsockname(), timeout=60))
                        stream.setblocking(False)
                    cmd = command(backend, peer, '--network', '--clock', '--read-file', 'payload',
                                  source=SOURCE.with_name('wasm-worker-network-overlap.crk'),
                                  workers=1 if mode == b'c' else 2, stream=stream)
                    with worker_host(cmd, cwd=folder, env=env, stream=stream) as host:
                        with server.accept()[0] as client:
                            client.settimeout(60)
                            client.sendall(mode + b'ab')
                            # Release the suffix only after the receive has
                            # blocked. In parallel mode also wait for the file.
                            expected = b'bwf' if parallel else b'bw'
                            end = time.monotonic() + 60
                            while not set(expected).issubset(events := trace.read_bytes()):
                                if host.poll() is not None or time.monotonic() >= end:
                                    self.fail(f'worker transfer rendezvous stalled: {events!r}, '
                                              f'launcher status {host.poll()!r}')
                                time.sleep(0.01)
                            if mode == b'c':
                                # No suffix until the guest has joined the cancelled
                                # task and reported its exact transferred prefix.
                                self.assertEqual(receive(client, 2), b'ab')
                            client.sendall(b'cd')
                            self.assertEqual(receive(client, 5), b'abcdf')
                            self.assertEqual(client.recv(1), b'')
                        out, err = host.communicate(timeout=60)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    if handoff:
                        # The worker must receive the prefix. The caller
                        # completes the file read and resumes after the join.
                        self.assertGreater(int((folder / 'lane-b').read_text()), 0)
                        self.assertEqual(int((folder / 'lane-f').read_text()), 0)
                        self.assertEqual(int((folder / 'lane-d').read_text()), 0)
                    order = trace.read_bytes()
                    self.assertEqual(sorted(order), sorted(b'bwdf'))
                    self.assertLess(order.index(b'w'), order.index(b'f'))
                    self.assertEqual(order.index(b'f') < order.index(b'd'), parallel)

    def test_write_half_progresses_while_read_half_waits(self):
        self.check_duplex_recovery(deadline=True)

    def test_cancelled_worker_reports_prefix_and_resumes(self):
        self.check_duplex_recovery(deadline=False)

    def check_duplex_recovery(self, *, deadline):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                server, peer = bound(stack)
                server.listen(1)
                server.settimeout(60)
                cmd = command(backend, peer, '--network', '--clock',
                              source=SOURCE.with_name('stream-net-duplex-wait.crk'))
                with worker_host(cmd) as host:
                    with server.accept()[0] as client:
                        client.settimeout(60)
                        # In cancellation mode, have the prefix queued
                        # when the worker enters the interruptible read.
                        client.sendall(b'd' if deadline else b'cab')
                        self.assertEqual(receive(client, 5), b'ready')
                        if deadline:
                            client.sendall(b'ab')
                        self.assertEqual(receive(client, 2), b'ab')
                        client.sendall(b'cd')
                        client.shutdown(socket.SHUT_WR)
                        self.assertEqual(receive(client, 4), b'abcd')
                    out, err = host.communicate(timeout=60)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))

    def test_missing_explicit_grants_do_not_reach_peer(self):
        for backend in BACKENDS:
            for grants, message in [((), b'explicit --network grant'),
                                    (('--network', '--clock'), b'files'),
                                    (('--network', '--read-file', 'payload'), b'forbidden effects: clock')]:
                with self.subTest(backend=backend, grants=grants), ExitStack() as stack:
                    server, peer = bound(stack)
                    server.listen(1)
                    result = subprocess.run(command(backend, peer, *grants), capture_output=True, timeout=60)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    server.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        server.accept()

    def test_existing_file_requires_its_own_grant(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                (folder / 'payload').write_bytes(b'f')
                (folder / 'other').write_bytes(b'x')
                server, peer = bound(stack)
                server.listen(1)
                server.settimeout(60)
                source = folder / 'denied.crk'
                source.write_text(SOURCE.read_text(encoding='utf-8').replace(
                    'fs.open_path(system.anywhere, "payload") catch return 1',
                    '''fs.open_path(system.anywhere, "payload") catch |why| {
        if why != fs.Error.NotGranted { return 12 }
        mut conn = net.take(move system) catch return 13
        defer net.discard(move conn)
        mut sent: usize = 0
        net.write_all(mut conn, "denied", mut sent) catch return 14
        return 1
    }''',
                ), encoding='utf-8')
                cmd = command(backend, peer, '--network', '--clock', '--read-file', 'other', source=source)
                with worker_host(cmd, cwd=folder) as host:
                    with server.accept()[0] as client:
                        client.settimeout(60)
                        self.assertEqual(receive(client, 6), b'denied')
                        self.assertEqual(client.recv(1), b'')
                    out, err = host.communicate(timeout=60)
                    self.assertEqual((host.returncode, out, err), (1, b'', b'no parallel group executed\n'))

    def test_windows_read_commit_survives_busy_count_marker(self):
        # Exercise the Windows publication protocol even on POSIX. Inject a
        # sharing violation after readSync consumes the first two bytes.
        module = (run.ROOT / 'runtime/js/wasm-task-network.mjs').as_uri()
        probe = """
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
const {rmdirSync} = fs;
let failures = 1;
let attempts = 0;
fs.rmdirSync = path => {
    ++attempts;
    if (failures-- > 0) throw Object.assign(new Error('busy count'), {code: 'EBUSY'});
    rmdirSync(path);
};
syncBuiltinESMExports();
const {networkImports} = await import(process.argv[1]);
const memory = new WebAssembly.Memory({initial: 1, maximum: 1, shared: true});
const bytes = Buffer.from(memory.buffer);
const reader = fs.openSync('input', 'r');
const writer = fs.openSync('output', 'w');
const grant = {words: new Int32Array(new SharedArrayBuffer(16)), reader, writer, ready: 'ready', mode: 0};
const owner = networkImports(memory, grant);
const other = networkImports(memory, structuredClone(grant));
assert.equal(owner.net_take(), 0);
fs.mkdirSync('ready/2');
assert.equal(owner.net_read(0, 4), 2);
assert.equal(attempts, 2);
assert.equal(bytes.toString('ascii', 0, 2), 'ab');
assert.deepEqual(fs.readdirSync('ready'), []);
fs.mkdirSync('ready/2');
failures = Infinity;
assert.equal(other.net_read(2, 4), 2);
assert.equal(bytes.toString('ascii', 0, 4), 'abcd');
assert.equal(owner.net_read(4, 2), -1);
assert.equal(fs.readFileSync(reader, 'ascii'), 'ef');
assert.equal(owner.net_close(1), 0);
"""
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'ready').mkdir()
            Path(folder, 'input').write_bytes(b'abcdef')
            script = subprocess.run([NODE, '--input-type=module', '-e', probe, module],
                                    cwd=folder, capture_output=True, timeout=60)
            self.assertEqual(script.returncode, 0, script.stderr)

    def test_two_instances_cannot_consume_the_same_grant(self):
        module = (run.ROOT / 'runtime/js/wasm-task-network.mjs').as_uri()
        with ExitStack() as stack:
            if os.name == 'nt':
                from tools.connected_stream._node_pipes import NodeNetworkPipes
                pipes = NodeNetworkPipes(stack, overlapped=False)
                args = [stack.enter_context(tempfile.TemporaryDirectory())]
                options = dict(stdin=pipes.reader, stdout=pipes.writer)
            else:
                pipes = run.NetworkPipes(stack)
                for fd in pipes.handles:
                    os.set_blocking(fd, False)
                args = list(map(str, pipes.handles))
                options = dict(pass_fds=pipes.handles)
            # Use two independently instantiated import sets and a structured
            # clone of the grant, just as a Worker receives.
            probe = '''
import assert from 'node:assert/strict';
const {openNetwork, networkImports} = await import(process.argv[1]);
const opened = process.platform === 'win32'
    ? openNetwork(0, 1, true, process.argv[2])
    : openNetwork(Number(process.argv[2]), Number(process.argv[3]), false);
const memory = new WebAssembly.Memory({initial: 1, maximum: 1, shared: true});
const owner = networkImports(memory, opened.network);
const other = networkImports(memory, structuredClone(opened.network));
assert.equal(networkImports(memory).net_take(), -1);
assert.equal(other.net_read(0, 1), -1);
assert.equal(owner.net_take(), 0);
assert.equal(other.net_take(), -1);
assert.equal(other.net_close(2), -1);
assert.equal(owner.net_close(1), 0);
assert.equal(other.net_take(), -1);
assert.equal(owner.net_write(0, 1), -1);
opened.dispose();

// Independent slots use the Windows stdio bridge and a separate shared
// claim table. Claims themselves must never call into the bridge.
const {openSlots} = await import(new URL('./wasm-task-grants.mjs', process.argv[1]));
const slots = openSlots('stdio', 2);
const left = networkImports(memory, slots.network);
const right = networkImports(memory, structuredClone(slots.network));
assert.equal(left.net_grant_claim(0), 0);
assert.equal(right.net_grant_claim(0), -1);
assert.equal(right.net_grant_claim(1), 1);
assert.equal(left.net_grant_claim(1), -1);
assert.equal(left.net_grant_claim(2), -1);
slots.dispose();
'''
            script = subprocess.run([NODE, '--input-type=module', '-e', probe, module, *args],
                                    **options, stderr=subprocess.PIPE, timeout=60)
            self.assertEqual(script.returncode, 0, script.stderr)

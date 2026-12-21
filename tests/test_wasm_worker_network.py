"""A worker TCP grant is affine and a timed transfer can resume in the caller."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

from test_connected_stream import receive
from test_net_endpoints import bound
from tools.connected_stream import run


SOURCE = run.ROOT / 'tests/fixtures/wasm-worker-network.crk'
NODE = shutil.which('node')
BACKENDS = ('wasm', 'direct-wasm') if shutil.which('clang') and shutil.which('wasm-ld') else ('direct-wasm',)


def command(backend, peer, *grants, source=SOURCE):
    return [sys.executable, run.ROOT / 'crank-stream', source, '--backend', backend,
            '--workers', '2', '--connect', peer, '--peer', peer, '--timeout', '15', *grants]


@contextmanager
def worker_host(cmd, *, cwd=None):
    with subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as host:
        try:
            yield host
        except Exception as exc:
            # Early EOF can mask an error raised by the guest launcher.
            try:
                _, err = host.communicate(timeout=2)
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
    def test_deadline_reports_prefix_and_preserves_connection_and_sibling(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
                Path(folder, 'payload').write_bytes(b'f')
                server, peer = bound(stack)
                server.listen(1)
                server.settimeout(35)
                cmd = command(backend, peer, '--network', '--clock', '--read-file', 'payload')
                with worker_host(cmd, cwd=folder) as host:
                    with server.accept()[0] as client:
                        client.settimeout(15)
                        client.sendall(b'!ab')
                        # Hold the last two bytes until the timed worker
                        # receive reports its prefix and file sibling result.
                        self.assertEqual(receive(client, 3), b'abf')
                        client.sendall(b'cd')
                        client.shutdown(socket.SHUT_WR)
                        self.assertEqual(receive(client, 4), b'abcd')
                        self.assertEqual(client.recv(1), b'')
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))

    def test_write_half_progresses_while_read_half_waits(self):
        self.check_duplex_recovery(deadline=True)

    def test_cancelled_worker_reports_prefix_and_resumes(self):
        self.check_duplex_recovery(deadline=False)

    def check_duplex_recovery(self, *, deadline):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                server, peer = bound(stack)
                server.listen(1)
                server.settimeout(35)
                cmd = command(backend, peer, '--network', '--clock',
                              source=SOURCE.with_name('stream-net-duplex-wait.crk'))
                with worker_host(cmd) as host:
                    with server.accept()[0] as client:
                        client.settimeout(15)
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
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))

    def test_missing_explicit_grants_do_not_reach_peer(self):
        for backend in BACKENDS:
            for grants, message in [((), b'preconnected --network grant'),
                                    (('--network', '--clock'), b'files'),
                                    (('--network', '--read-file', 'payload'), b'forbidden effects: clock')]:
                with self.subTest(backend=backend, grants=grants), ExitStack() as stack:
                    server, peer = bound(stack)
                    server.listen(1)
                    result = subprocess.run(command(backend, peer, *grants), capture_output=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    server.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        server.accept()

    @unittest.skipUnless(os.name == 'posix', 'uses inherited private pipe descriptors')
    def test_two_instances_cannot_consume_the_same_grant(self):
        module = (run.ROOT / 'runtime/js/wasm-task-network.mjs').as_uri()
        with ExitStack() as stack:
            pipes = run.NetworkPipes(stack)
            for fd in pipes.handles:
                os.set_blocking(fd, False)
            # Use two independently instantiated import sets and a structured
            # clone of the grant, just as a Worker receives.
            probe = '''
import assert from 'node:assert/strict';
const {openNetwork, networkImports} = await import(process.argv[1]);
const opened = openNetwork(Number(process.argv[2]), Number(process.argv[3]), false);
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
'''
            script = subprocess.run([NODE, '--input-type=module', '-e', probe, module, *map(str, pipes.handles)],
                                    pass_fds=pipes.handles, capture_output=True, timeout=5)
            self.assertEqual(script.returncode, 0, script.stderr)

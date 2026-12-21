"""Granted TCP pipes and a separate temporary file tree, on four engines."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from test_connected_stream import HOST, pair, receive
from tools.connected_stream import run


SOURCE = run.HERE / 'reverse.crk'
ENGINES = ('interpreter', 'native', 'wasm', 'direct-wasm')


@contextmanager
def session(folder, engine, *options, source=SOURCE):
    with pair() as (stream, peer, name):
        fd = stream.fileno()
        args = [sys.executable, HOST, source, '--peer', name, '--fd', str(fd),
                '--backend', engine, '--scratch-files', *options]
        with subprocess.Popen(args, pass_fds=(fd,), env=dict(os.environ, TMPDIR=folder),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            stream.close()
            try:
                yield peer, child
            finally:
                if child.poll() is None:
                    child.kill()


@unittest.skipUnless(sys.platform.startswith('linux') and Path('/proc/self/fd').is_dir(),
                     'scratch files require Linux with /proc/self/fd')
class ScratchStreams(unittest.TestCase):
    def test_scratch_is_explicit_and_never_grants_arbitrary_paths(self):
        for target in ('native', 'wasm'):
            with self.assertRaisesRegex(PermissionError, 'forbidden effects: files'):
                run.program(SOURCE, target)
            with self.assertRaisesRegex(PermissionError, 'anywhere'):
                run.program(run.ROOT / 'tests/fixtures/task-file-deadline-group.crk', target, scratch=True)

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'requires Clang and Node')
    def test_staged_order_and_cleanup_on_success_and_short_request(self):
        records = [bytes((i, 0, 255 - i, 10)) for i in range(255)]
        for engine in ENGINES:
            for short in (False, True):
                with self.subTest(engine=engine, short=short), tempfile.TemporaryDirectory() as root:
                    with session(root, engine) as (peer, child):
                        # Hold back the last byte of record two. Check that the first
                        # write ran before the blocking read and the guest sees no
                        # build artifacts or files from an earlier connection.
                        peer.sendall(b'\xff' + records[0] + records[1][:3])
                        until = time.monotonic() + 25
                        while time.monotonic() < until and child.poll() is None:
                            found = list(Path(root).glob('crank-stream-*/scratch/records'))
                            if found and found[0].stat().st_size == 4:
                                break
                            time.sleep(0.02)
                        else:
                            self.fail(f'guest did not stage record one, status {child.poll()}')
                        self.assertEqual(list(found[0].parent.iterdir()), found)
                        self.assertEqual(found[0].read_bytes(), records[0])
                        if not short:
                            peer.sendall(records[1][3:] + b''.join(records[2:]))
                        peer.shutdown(socket.SHUT_WR)
                        expected = b'' if short else b''.join(reversed(records))
                        self.assertEqual(receive(peer, len(expected) + 1), expected)
                        out, err = child.communicate(timeout=20)
                        self.assertEqual((child.returncode, out, err), (3 if short else 0, b'', b''))
                    self.assertFalse(list(Path(root).glob('crank-stream-*')))

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'requires Clang and Node')
    def test_cancelled_socket_transfers_and_ordered_file_task(self):
        source = run.ROOT / 'tests/fixtures/stream-net-tasks.crk'
        for engine in ENGINES:
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as root:
                with session(root, engine, '--network', '--clock', source=source) as (peer, child):
                    # Neither cancelled transfer may touch the socket. The
                    # first live task must run before the second can block.
                    until = time.monotonic() + 25
                    while time.monotonic() < until and child.poll() is None:
                        found = list(Path(root).glob('crank-stream-*/scratch/stage'))
                        if found and found[0].read_bytes() == b'ready':
                            break
                        time.sleep(0.02)
                    else:
                        self.fail(f'guest did not stage marker, status {child.poll()}')
                    peer.sendall(b'\xff\x00AB')
                    peer.shutdown(socket.SHUT_WR)
                    self.assertEqual(receive(peer, 5), b'\xff\x00AB')
                    out, err = child.communicate(timeout=20)
                    self.assertEqual((child.returncode, out, err), (0, b'', b''))
                self.assertFalse(list(Path(root).glob('crank-stream-*')))

    def test_idle_deadline_removes_incomplete_spool(self):
        with tempfile.TemporaryDirectory() as root:
            with session(root, 'interpreter', '--idle-timeout', '3') as (peer, child):
                peer.sendall(b'\x02abcd')
                out, err = child.communicate(timeout=20)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'timed out', err)
            self.assertFalse(list(Path(root).glob('crank-stream-*')))

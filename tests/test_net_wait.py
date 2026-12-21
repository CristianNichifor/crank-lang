"""A partial TCP frame followed by a stalled peer, without closing the session."""
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import sys
import subprocess
import tempfile
import unittest

from test_connected_stream import launch, pair, receive
from tools.connected_stream import run


GUEST = Path(__file__).resolve().parent / 'fixtures/stream-net-wait.crk'


class NetworkWaitTests(unittest.TestCase):
    def test_guest_clock_is_a_separate_grant(self):
        with self.assertRaisesRegex(PermissionError, 'forbidden effects: clock'):
            run.program(GUEST, 'native', network=True)

    def test_deadline_keeps_progress_and_leaves_connection_usable(self):
        engines = ('native', 'interpreter', 'wasm', 'direct-wasm')
        for engine in engines:
            with self.subTest(engine=engine), pair() as (stream, peer, name):
                with launch(stream, name, engine, GUEST, network=True, clock=True) as host:
                    stream.close()
                    try:
                        peer.sendall(b'!ab')
                        self.assertEqual(receive(peer, 2), b'ab')
                        peer.sendall(b'cd')
                        peer.shutdown(socket.SHUT_WR)
                        self.assertEqual(receive(peer, 4), b'abcd')
                        out, err = host.communicate(timeout=20)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    finally:
                        if host.poll() is None:
                            host.kill()

    @unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32'), 'requires hosted native parallel I/O')
    def test_sibling_interrupts_stalled_read_and_preserves_partial_frame(self):
        source = GUEST.with_name('stream-net-signal.crk')
        with pair() as (stream, peer, name):
            with launch(stream, name, 'native', source, network=True, clock=True,
                        parallel_io_threads=2) as host:
                stream.close()
                try:
                    peer.sendall(b'!ab')
                    self.assertEqual(receive(peer, 2), b'ab')
                    peer.sendall(b'cd')
                    peer.shutdown(socket.SHUT_WR)
                    out, err = host.communicate(timeout=20)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))
                except ConnectionResetError as exc:
                    out, err = host.communicate(timeout=20)
                    exc.add_note(f"stream host exited {host.returncode}, stdout={out!r}, stderr={err!r}")
                    raise
                finally:
                    if host.poll() is None:
                        host.kill()

    @unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32'), 'requires hosted native parallel I/O')
    def test_split_transfers_keep_the_partial_read_after_deadline_or_cancel(self):
        source = GUEST.with_name('stream-net-duplex-wait.crk')
        for mode in (b'd', b'c'):
            with self.subTest(mode=mode), pair() as (stream, peer, name):
                with launch(stream, name, 'native', source, network=True, clock=True,
                            parallel_io_threads=2) as host:
                    stream.close()
                    try:
                        # With a deadline, the peer sends nothing until the other direction
                        # makes progress. For cancellation, buffer the prefix before signaling.
                        peer.sendall(b'd' if mode == b'd' else b'cab')
                        self.assertEqual(receive(peer, 5), b'ready')
                        if mode == b'd':
                            peer.sendall(b'ab')
                        self.assertEqual(receive(peer, 2), b'ab')
                        peer.sendall(b'cd')
                        peer.shutdown(socket.SHUT_WR)
                        self.assertEqual(receive(peer, 4), b'abcd')
                        out, err = host.communicate(timeout=10)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    finally:
                        if host.poll() is None:
                            host.kill()

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux pipe short-write behavior')
    def test_sibling_interrupts_write_after_pipe_accepts_a_prefix(self):
        self.check_partial_pipe_write(GUEST.with_name('stream-net-signal.crk'), b'w')

    @unittest.skipUnless(sys.platform == 'linux', 'requires Linux pipe short-write behavior')
    def test_split_write_deadline_keeps_the_accepted_prefix(self):
        self.check_partial_pipe_write(GUEST.with_name('stream-net-duplex-wait.crk'), b'wab')

    def check_partial_pipe_write(self, source, input_bytes):
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            pipes = run.NetworkPipes(stack)
            argv = run.command(source, 'native', Path(root, 'build'), pipes.handles,
                               clock=True, parallel_io_threads=2)
            fd = pipes.writer.fileno()
            window = os.fpathconf(fd, 'PC_PIPE_BUF')
            os.set_blocking(fd, False)
            written = 0
            with self.assertRaises(BlockingIOError):
                while True:
                    written += os.write(fd, bytes(window))
            self.assertEqual(pipes.from_guest.read(window), bytes(window))
            os.set_blocking(fd, True)
            pipes.into_guest.write(input_bytes)
            result = subprocess.run(argv, pass_fds=pipes.handles, capture_output=True, timeout=10)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'', b''))
            self.assertTrue(os.get_blocking(fd))
            pipes.writer.close()
            self.assertEqual(pipes.from_guest.read(), bytes(written - window) + b'x' * window)

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX pipe descriptors')
    def test_native_full_output_pipe_returns_without_consuming_a_retry(self):
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            source = Path(root, 'guest.crk')
            template = GUEST.with_name('stream-net-deadline.crk').read_text(encoding='utf-8')
            source.write_text(template.replace('from_nanos(10)', 'from_millis(250)'), encoding='utf-8')
            pipes = run.NetworkPipes(stack)
            argv = run.command(source, 'native', Path(root, 'build'), pipes.handles, clock=True)
            pipes.into_guest.write(b'abcd')
            fd = pipes.writer.fileno()
            os.set_blocking(fd, False)
            for block in (bytes(4096), bytes(1)):
                with self.assertRaises(BlockingIOError):
                    while True:
                        os.write(fd, block)
            os.set_blocking(fd, True)
            result = subprocess.run(argv, pass_fds=pipes.handles, capture_output=True, timeout=10)
            # Status 40 reports deadline expiry with all four bytes received
            # and no output accepted. The shared pipe flags must be restored.
            self.assertEqual(result.returncode, 40, result.stderr)
            self.assertTrue(os.get_blocking(fd))

    @unittest.skipUnless(os.name == 'nt', 'requires Windows named pipes')
    def test_windows_node_full_output_pipe_returns_without_consuming_a_retry(self):
        import _winapi
        import msvcrt

        from tools.connected_stream._node_pipes import NodeNetworkPipes

        for engine in ('wasm', 'direct-wasm'):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as root, ExitStack() as stack:
                source = Path(root, 'guest.crk')
                template = GUEST.with_name('stream-net-deadline.crk').read_text(encoding='utf-8')
                source.write_text(template.replace('from_nanos(10)', 'from_millis(250)'), encoding='utf-8')
                pipes = NodeNetworkPipes(stack, overlapped=False)
                argv = run.command(source, engine, Path(root, 'build'), (0, 1), clock=True)
                pipes.into_guest.write(b'abcd')
                total = 0
                writer = msvcrt.get_osfhandle(pipes.writer.fileno())
                while True:
                    count, error = _winapi.WriteFile(writer, bytes(4096))
                    self.assertEqual(error, 0)
                    if not count:
                        break
                    total += count
                self.assertGreater(total, 0)
                with pipes.launch(argv, root) as child:
                    try:
                        # Keep both the input and full output pipes open.
                        self.assertEqual(child.wait(timeout=10), 40)
                    finally:
                        if child.poll() is None:
                            child.kill()
                    self.assertEqual(child.stdout.readall(), bytes(total))

"""A partial TCP frame followed by a stalled peer, without closing the session."""
from contextlib import ExitStack
import os
from pathlib import Path
import socket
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
        engines = ('native', 'interpreter', 'wasm', 'direct-wasm') if os.name == 'posix' else ('native', 'interpreter')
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

"""A blocked slot cannot prevent another worker's socket from progressing."""
from contextlib import ExitStack
from pathlib import Path
import select
import shutil
import socket
import tempfile
import threading
import sys
import unittest
from unittest.mock import patch

from test_connected_stream import pair, receive
from test_net_grants import launch_grants
from test_wasm_worker_network import BACKENDS
from tools.connected_stream import run
from tools.connected_stream._worker_grants import launch, launch_stdio, ready

SOURCE = Path(__file__).parent / 'fixtures' / 'worker-grant-slots.crk'


@unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32') and shutil.which('node'), 'requires Node worker grants')
class SlotTests(unittest.TestCase):
    def launch(self, backend, sockets, workers=2):
        return launch_grants(sockets[0], sockets[1:], backend=backend, source=SOURCE,
                             options=('--workers', str(workers), '--clock'))

    def test_single_worker_refuses_mixed_grant_calls(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'mixed.crk'
            source.write_text(SOURCE.read_text().replace(
                'net.write_grant_suspending(mut ready, view("!"), ref signal, clock, deadline)',
                'net.try_write_grant(mut ready, view("!"))').replace(
                'sent = try task.join(move marker)', 'sent = task.join(move marker) catch 0'))
            self.check_refusal(source, b'requires at least 2 Wasm workers')

    def test_general_network_calls_require_stack_space_before_launch(self):
        self.check_refusal(SOURCE.with_name('general-io.crk'), b'requires at least 2 Wasm workers')

    def test_single_worker_rotates_stalled_grants(self):
        self.check_rotation('worker-grant-rounds.crk')

    def test_compute_runs_once_between_stalled_grants(self):
        self.check_rotation('worker-grant-compute.crk')

    def test_compute_in_a_grant_round_still_rejects_allocation(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'allocation.crk'
            source.write_text(SOURCE.with_name('worker-grant-compute.crk').read_text().replace(
                'let previous =', 'let heap = system_allocator() let previous ='))
            self.check_refusal(source, b'compute-only worker forbids allocate')

    def check_refusal(self, source, expected):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                sockets = [stack.enter_context(pair()) for _ in range(3)]
                with launch_grants(sockets[0], sockets[1:], backend=backend, source=source,
                                   options=('--workers', '1', '--clock')) as host:
                    out, err = host.communicate(timeout=15)
                    self.assertNotEqual(host.returncode, 0)
                    self.assertEqual(out, b'')
                    self.assertIn(expected, err)

    def check_rotation(self, fixture):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                sockets = [stack.enter_context(pair()) for _ in range(3)]
                # The caller and its peer start the outer reads. The middle
                # write sits behind them and must release both peers.
                sockets[0][1].sendall(b'a')
                source = SOURCE.with_name(fixture)
                with launch_grants(sockets[0], sockets[1:], backend=backend, source=source,
                                   options=('--workers', '1', '--clock')) as host:
                    try:
                        for stream, _, _ in sockets:
                            stream.close()
                        marker = receive(sockets[2][1], 1)
                        if marker == b'!':
                            sockets[0][1].sendall(b'b')
                            sockets[1][1].shutdown(socket.SHUT_WR)
                        out, err = host.communicate(timeout=15)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                        self.assertEqual(marker, b'!')
                        self.assertEqual(sockets[2][1].recv(1), b'')
                    finally:
                        if host.poll() is None:
                            host.kill()

    def test_alias_and_wrong_peer_are_rejected(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.check_alias_and_wrong_peer(backend)

    def check_alias_and_wrong_peer(self, backend):
        with pair() as first, pair() as second, first[0].dup() as alias:
            for grant, expected in (((alias, first[1], first[2]), b'distinct sockets'),
                                    ((second[0], second[1], first[2]), b'endpoint not granted')):
                with self.launch(backend, [first, grant]) as host:
                    _, err = host.communicate(timeout=15)
                    self.assertEqual(host.returncode, 1)
                    self.assertIn(expected, err)

    def test_private_stdio_transport(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.check_stdio(backend)

    def check_stdio(self, backend):
        # Exercise the Windows bridge on POSIX too, including concurrent waits.
        with ExitStack() as stack:
            sockets = [stack.enter_context(pair()) for _ in range(3)]
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            typed = run.program(SOURCE, 'wasm', network=True, clock=True, parallel_io=True)
            argv = run.worker_command(typed, backend, folder, ['stdio', 3], 2, (), 'slots')

            def respond():
                if receive(sockets[2][1], 1) == b'!':
                    sockets[0][1].sendall(b'a')
                    sockets[1][1].shutdown(socket.SHUT_WR)

            peer = threading.Thread(target=respond)
            peer.start()
            try:
                status = launch_stdio([s[0] for s in sockets], argv, 12, False)
                self.assertEqual(status, 0)
            finally:
                for stream, _, _ in sockets:
                    stream.close()
                peer.join()

    def test_two_stalls_and_one_ready_peer(self):
        # The Windows probe must exercise both emitters through socket.share.
        if sys.platform == 'win32':
            self.assertEqual(set(BACKENDS), {'wasm', 'direct-wasm'})
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                sockets = [stack.enter_context(pair()) for _ in range(3)]
                with self.launch(backend, sockets) as host:
                    try:
                        for stream, _, _ in sockets:
                            stream.close()
                        marker = receive(sockets[2][1], 1)
                        if marker == b'!':
                            sockets[0][1].sendall(b'a')
                            sockets[1][1].shutdown(socket.SHUT_WR)
                        out, err = host.communicate(timeout=15)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                        self.assertEqual(marker, b'!')
                    finally:
                        if host.poll() is None:
                            host.kill()


@unittest.skipUnless(hasattr(select, 'poll'), 'POSIX control sockets')
class BridgeTests(unittest.TestCase):
    def test_mask_and_remaining_budget(self):
        with pair() as (stream, _, _), patch('select.poll') as poll, patch('time.monotonic') as clock:
            clock.side_effect = [0, 0, .05, .05, .075]
            poll.return_value.poll.side_effect = [[(stream.fileno(), select.POLLOUT)], []]
            self.assertEqual(ready([stream], 1, 75, threading.Event()), 0)
            self.assertEqual([call.args[0] for call in poll.return_value.poll.call_args_list], [50, 25])

    def test_launch_failure_releases_bridges(self):
        with pair() as first, pair() as second, patch('subprocess.Popen', side_effect=OSError('startup')):
            before = set(threading.enumerate())
            with self.assertRaisesRegex(OSError, 'startup'):
                launch([first[0], second[0]], lambda fds: ['node'], 1)
            self.assertFalse(set(threading.enumerate()) - before)
            first[0].sendall(b'x')
            self.assertEqual(receive(first[1], 1), b'x')

"""One poll loop for independent host descriptors and isolated TCP guests."""
import os
import select
import signal
import socket
import time
import unittest

from test_stream_peers import clients, endpoint, launch, receive
from tools.connected_stream._readiness import schedule


@unittest.skipUnless(os.name == 'posix' and hasattr(select, 'poll'), 'POSIX poll')
class PollTasks(unittest.TestCase):
    def test_hot_descriptor_cannot_starve_other_descriptor_or_timer(self):
        turns = []
        end = time.monotonic() + 2

        def read(source, label, count):
            data = b''
            while len(data) < count:
                events = yield [(source, select.POLLIN)], end
                self.assertTrue(events)
                data += os.read(source, 1)
                turns.append(label)
            return data

        def timer():
            events = yield [], time.monotonic()
            self.assertEqual(events, [])
            turns.append('timer')

        r, w = os.pipe()
        try:
            os.set_blocking(r, False)
            os.write(w, b'123')
            first, second = socket.socketpair()
            with first, second:
                second.sendall(b'x')
                first.setblocking(False)
                self.assertEqual(schedule([read(r, 'pipe', 3), read(first.fileno(), 'socket', 1), timer()]),
                                 [b'123', b'x', None])
            self.assertEqual(turns, ['pipe', 'socket', 'timer', 'pipe', 'pipe'])
        finally:
            os.close(w)
            os.close(r)

    def test_duplicate_waits_cancel_tasks_and_batch_is_bounded(self):
        closed = []

        def wait(i):
            try:
                yield [(0, select.POLLIN)], time.monotonic() + 5
            finally:
                closed.append(i)

        with self.assertRaisesRegex(ValueError, 'duplicate'):
            schedule([wait(1), wait(2)])
        self.assertCountEqual(closed, [1, 2])
        with self.assertRaisesRegex(ValueError, 'eight'):
            schedule([wait(i) for i in range(9)])
        self.assertEqual(len(closed), 2)


@unittest.skipUnless(os.name == 'posix' and hasattr(select, 'poll'), 'POSIX poll')
class PollPeers(unittest.TestCase):
    def test_network_second_finishes_while_first_is_waiting(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), clients(2) as (server, peers):
                first, second = peers
                for peer in peers:
                    peer.connect(server.getsockname())
                with launch(server, list(map(endpoint, peers)), backend,
                            extra=['--poll-peers', '--request-bytes', '4']) as child:
                    second.sendall(b'\x00\xffok')
                    self.assertEqual(receive(second, 4), b'\x00\xffok')
                    self.assertEqual(second.recv(1), b'')
                    first.sendall(b'next')
                    self.assertEqual(receive(first, 4), b'next')
                    self.assertEqual(child.communicate(timeout=60), (b'', b''))
                    self.assertEqual(child.returncode, 0)

    def test_wrong_second_client_closes_first_before_guest_launch(self):
        with clients() as (server, peers):
            for i in (0, 2, 1):
                peers[i].connect(server.getsockname())
            with launch(server, list(map(endpoint, peers[:2])), network=False, extra=['--poll-peers']) as child:
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertEqual(peers[0].recv(1), b'')
            with server.accept()[0] as queued:
                self.assertEqual(queued.getpeername(), peers[1].getsockname())

    def test_idle_deadline_and_signal_close_all_streams(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), clients(2) as (server, peers):
                for peer in peers:
                    peer.connect(server.getsockname())
                extra = ['--poll-peers'] if cancel else ['--poll-peers', '--idle-timeout', '3']
                with launch(server, list(map(endpoint, peers)), network=False, extra=extra) as child:
                    if cancel:
                        for peer in peers:
                            self.assertEqual(receive(peer, 6), b'ready\n')
                        child.terminate()
                    out, err = child.communicate(timeout=60)
                    self.assertEqual((child.returncode, out), (128 + signal.SIGTERM if cancel else 1, b''))
                    if not cancel:
                        self.assertIn(b'idle stream timed out', err)
                    for peer in peers:
                        self.assertTrue(b'ready\n'.startswith(receive(peer, 6)))
                        self.assertEqual(peer.recv(1), b'')

    def test_guest_exit_status_in_grant_order(self):
        with clients(2) as (server, peers):
            for peer in peers:
                peer.connect(server.getsockname())
            with launch(server, list(map(endpoint, peers)), extra=['--poll-peers']) as child:
                peers[1].shutdown(socket.SHUT_WR)
                self.assertEqual(peers[1].recv(1), b'')
                peers[0].sendall(b'abc')
                peers[0].shutdown(socket.SHUT_WR)
                self.assertEqual(child.communicate(timeout=60), (b'', b''))
                self.assertEqual(child.returncode, 13)

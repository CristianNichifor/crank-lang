"""Windows shared listener IOCP and portable completion-pump tests."""
import asyncio
import os
import socket
import sys
import unittest
from unittest.mock import Mock

from test_shared_socket_peers import shared_listener
from test_stream_peers import clients, receive
from tools.connected_stream import _iocp, run


class CompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_completions_drain_both_directions_before_next_read(self):
        stream = Mock()
        child = Mock(returncode=17)
        child.poll.return_value = 17
        sent = bytearray()
        written = bytearray()
        drained = asyncio.Event()

        class Port:
            async def recv(self, handle, size):
                if handle is stream:
                    if not written:
                        return b'abcd'
                    if written != b'abcd':
                        raise AssertionError('read before draining pipe')
                    drained.set()
                    return b''
                if not sent:
                    return b'1234'
                if sent != b'1234':
                    raise AssertionError('read before draining socket')
                await drained.wait()
                return b''

            async def send(self, handle, data):
                await asyncio.sleep(0)
                (sent if handle is stream else written).extend(data[:1])
                return 1

        result = await _iocp.relay(Port(), stream, child, run.RequestBody(stream, 4), 5, 1, 4)
        self.assertEqual((result, sent, written), (17, b'1234', b'abcd'))
        stream.shutdown.assert_called_once_with(socket.SHUT_WR)
        child.stdin.close.assert_called_once()

    async def test_blocked_completions_cancel_on_timeout(self):
        stream, child = Mock(), Mock()
        cancelled = []

        class Port:
            async def recv(self, handle, size):
                try:
                    await asyncio.Future()
                finally:
                    cancelled.append(handle)

        with self.assertRaisesRegex(TimeoutError, 'idle stream timed out'):
            await _iocp.relay(Port(), stream, child, run.RequestBody(stream, None), 10, .2, 4)
        self.assertCountEqual(cancelled, [stream, child.stdout])


@unittest.skipUnless(os.name == 'nt' and sys.version_info >= (3, 11), 'CPython Windows IOCP')
class WindowsPollPeers(unittest.TestCase):
    def test_second_network_guest_finishes_while_first_is_idle(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), clients(2) as (server, peers):
                for peer in peers:
                    peer.connect(server.getsockname())
                    peer.settimeout(60)
                clock = ('--clock',) if backend in ('wasm', 'direct-wasm') else ()
                with shared_listener(server, peers, '--poll-peers', '--backend', backend,
                                     '--request-bytes', '4', *clock, network=True) as host:
                    for peer, data in zip(reversed(peers), (b'\xff\0\r\n', b'abcd')):
                        peer.sendall(data)
                        self.assertEqual(receive(peer, 5), data)
                    out, err = host.communicate(timeout=60)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))

    def test_stdio_duplex_and_idle_cancellation(self):
        for idle in (False, True):
            with self.subTest(idle=idle), clients(2) as (server, peers):
                server.setblocking(True)
                for peer in peers:
                    peer.connect(server.getsockname())
                with shared_listener(server, peers, '--poll-peers', '--idle-timeout', '8' if idle else '60') as host:
                    for peer in peers:
                        self.assertEqual(receive(peer, 6), b'ready\n')
                    if not idle:
                        for peer in reversed(peers):
                            peer.sendall(b'x\0')
                            peer.shutdown(socket.SHUT_WR)
                            self.assertEqual(receive(peer, 7), b'x\0done\n')
                    out, err = host.communicate(timeout=60)
                    if idle:
                        self.assertEqual((host.returncode, out), (1, b''))
                        self.assertIn(b'idle stream timed out', err)
                    else:
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    for peer in peers:
                        self.assertEqual(peer.recv(1), b'')

    def test_peer_order_checked_before_launch(self):
        with clients() as (server, peers):
            for i in (0, 2, 1):
                peers[i].connect(server.getsockname())
            with shared_listener(server, peers[:2], '--poll-peers') as host:
                out, err = host.communicate(timeout=60)
                self.assertEqual((host.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertEqual(peers[0].recv(1), b'')

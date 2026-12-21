"""One WASI guest endpoint request. Nothing reaches TCP before exact validation."""
from contextlib import ExitStack
import socket
import struct
import unittest
from unittest.mock import Mock, patch

from test_net_endpoints import bound
from tools.connected_stream.run import EndpointGrant, endpoint
from tools.wasi_socket.host import BADF, INVAL, NONBLOCK, _Request


class WasiRequestHost(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.server, self.peer = bound(stack)
        self.server.listen(1)
        self.resources = stack.enter_context(ExitStack())
        self.frame = EndpointGrant(self.peer, None).frame()

    def request(self):
        return _Request(self.resources, endpoint(self.peer), None, 5)

    def test_fragmented_frame_then_status_then_binary(self):
        channel = self.request()
        self.assertTrue(channel.valid(4))
        self.assertFalse(channel.valid(3))
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('early connect')):
            for byte in self.frame[:-1]:
                self.assertEqual(channel.send(bytes([byte])), 1)
            with self.assertRaises(OSError):
                channel.recv(1)
        self.assertEqual(channel.send(self.frame[-1:]), 1)
        with self.server.accept()[0] as peer:
            peer.settimeout(5)
            peer.sendall(b'\x00')
            with self.assertRaises(OSError):
                channel.send(b'early')
            self.assertEqual(channel.recv(10), b'\x00')
            self.assertEqual(channel.recv(1), b'\x00')
            self.assertEqual(channel.send(b'\xff'), 1)
            channel.close()
            self.assertFalse(channel.valid(4))
            self.assertEqual(peer.recv(1), b'\xff')
            self.assertEqual(peer.recv(1), b'')

    def test_socket_readiness_requires_consuming_the_setup_status(self):
        channel = self.request()
        self.assertEqual(channel.set_flags(None, 4, NONBLOCK), INVAL)
        self.assertEqual(channel.send(self.frame), len(self.frame))
        with self.server.accept()[0] as peer:
            self.assertEqual(channel.set_flags(None, 4, NONBLOCK), INVAL)
            memory = Mock()
            memory.data_len.return_value = 84
            memory.read.return_value = struct.pack('<QB7xI28x', 7, 1, 4)
            caller = {'memory': memory}
            with patch('tools.wasi_socket.host.select.select') as poll:
                self.assertEqual(channel.poll(caller, 0, 48, 1, 80), 0)
                poll.assert_not_called()
            memory.write.assert_any_call(caller, struct.pack('<QHB21x', 7, BADF, 1), 48)
            self.assertEqual(channel.recv(1), b'\0')
            self.assertEqual(channel.set_flags(None, 4, NONBLOCK), 0)
            with self.assertRaises(BlockingIOError):
                channel.recv(1)
            peer.sendall(b'x')
            with patch('tools.wasi_socket.host.select.select', return_value=([channel.stream], [], [])) as poll:
                self.assertEqual(channel.poll(caller, 0, 48, 1, 80), 0)
                poll.assert_called_once_with([channel.stream], [], [], None)
            self.assertEqual(channel.set_flags(None, 4, 0), 0)
            self.assertEqual(channel.recv(1), b'x')

    def test_bad_padding_extra_data_and_truncation_cannot_dial(self):
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('unexpected connect')):
            for frame in (self.frame[:-1] + b'X', self.frame + b'extra'):
                channel = self.request()
                channel.send(frame)
                self.assertEqual(channel.recv(1), b'\1')
                with self.assertRaises(OSError):
                    channel.send(self.frame)
            channel = self.request()
            channel.send(self.frame[:-1])
            channel.close()
            self.assertFalse(channel.valid(4))

    def test_setup_error_consumes_request_and_is_reported_once(self):
        for error, status in ((TimeoutError, b'\2'), (ConnectionRefusedError, b'\3')):
            with patch.object(socket.socket, 'connect', side_effect=error) as connect:
                channel = self.request()
                channel.send(self.frame)
                self.assertEqual(channel.recv(1), status)
                with self.assertRaises(OSError):
                    channel.recv(1)
                with self.assertRaises(OSError):
                    channel.send(self.frame)
                connect.assert_called_once()

    def test_no_wildcards_wrong_family_or_invalid_timeout(self):
        for local in (bytes(6), endpoint('[::1]:4000')):
            with self.assertRaises((ValueError, PermissionError)):
                _Request(self.resources, endpoint(self.peer), local, 5)
        for timeout in (-1, 0, float('inf'), float('nan')):
            with self.assertRaises(ValueError):
                _Request(self.resources, endpoint(self.peer), None, timeout)

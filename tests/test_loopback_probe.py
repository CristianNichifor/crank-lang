"""Bounded TCP and UDP probes, without DNS, external peers or worker threads."""
import socket
import unittest
from unittest.mock import patch

from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks import loopback_probe as probe
from tools.checks.resolver_probe import _Resolver


def endpoint(port):
    return b'\x7f\0\0\x01' + port.to_bytes(2, 'big')


class LoopbackProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Grant every possible ephemeral assignment before asking the OS.
        # Keep sockets open throughout the tests instead of racing a rebind.
        cls.local = _NetworkPolicy(local=(endpoint(port) for port in range(65536)))
        cls.listening = _NetworkPolicy(local=cls.local.local, peers=cls.local.local)

    def test_denial_precedes_socket_creation_even_for_granted_nonloopback(self):
        for wire in (endpoint(1), b'\xc0\x00\x02\x01\x00\x50', bytes(6),
                     bytes(10) + b'\xff\xff' + endpoint(80)):
            policy = _NetworkPolicy() if wire == endpoint(1) else _NetworkPolicy(
                local=[wire, wire[-6:]], outbound=[wire, wire[-6:]])
            with self.subTest(wire=wire), patch.object(socket, 'socket') as create:
                with self.assertRaises(PermissionError), probe._connect(policy, wire):
                    self.fail('unexpected connection')
                with self.assertRaises(PermissionError), probe._bound(policy, wire, socket.SOCK_STREAM):
                    self.fail('unexpected listener')
                create.assert_not_called()

    def test_ungranted_assignment_and_failed_connect_close_socket(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bound:
            with patch.object(socket, 'socket', return_value=bound), patch.object(type(bound), 'listen') as listen:
                with self.assertRaises(PermissionError), probe._bound(
                        _NetworkPolicy(local=[endpoint(0)]), endpoint(0), socket.SOCK_STREAM):
                    self.fail('assigned port was not granted')
                listen.assert_not_called()
            self.assertEqual(bound.fileno(), -1)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            with (patch.object(socket, 'socket', return_value=client),
                  patch.object(type(client), 'connect', side_effect=ConnectionRefusedError()) as connect):
                with self.assertRaises(ConnectionRefusedError), probe._connect(
                        _NetworkPolicy(outbound=[endpoint(80)]), endpoint(80)):
                    self.fail('unexpected connection')
            connect.assert_called_once_with(('127.0.0.1', 80))
            self.assertEqual(client.fileno(), -1)

    def test_tcp_peer_check_transfer_eof_and_cleanup(self):
        with probe._bound(self.listening, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            remote = listener.local
            self.assertNotEqual(remote, endpoint(0))
            with probe._connect(_NetworkPolicy(outbound=[remote]), remote) as client:
                with probe._accept(server, listener) as stream:
                    self.assertEqual(stream._socket.getpeername(), client._socket.getsockname())
                    buffer = bytearray(b'???')
                    self.assertEqual(client.write(b'x'), 1)
                    self.assertEqual(stream.read_into(buffer), 1)
                    self.assertEqual(buffer, b'x??')
                    self.assertEqual(stream.write(b'y'), 1)
                    self.assertEqual(client.read_into(buffer), 1)
                    self.assertEqual(buffer, b'y??')
                self.assertEqual(stream._socket.fileno(), -1)
                self.assertEqual(client.read_into(buffer), 0)
                self.assertEqual(buffer, b'y??')
            self.assertEqual(client._socket.fileno(), -1)
        self.assertEqual(server.fileno(), -1)

    def test_tcp_explicit_close_consumes_connection(self):
        with probe._bound(self.listening, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            outbound = _NetworkPolicy(outbound=[listener.local])
            with probe._connect(outbound, listener.local) as client, probe._accept(server, listener) as stream:
                client.close()
                self.assertEqual(stream.read_into(bytearray(1)), 0)
                with self.assertRaisesRegex(ValueError, 'closed'):
                    client.close()
                with self.assertRaisesRegex(ValueError, 'closed'):
                    client.write(b'x')
                with self.assertRaisesRegex(ValueError, 'closed'):
                    client.read_into(bytearray(1))
            with self.assertRaisesRegex(ValueError, 'closed'):
                stream.write(b'x')

    def test_tcp_bounds_and_partial_write(self):
        with probe._bound(self.listening, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            outbound = _NetworkPolicy(outbound=[listener.local])
            with probe._connect(outbound, listener.local) as client, probe._accept(server, listener) as stream:
                with (patch.object(socket.socket, 'send', return_value=2) as send,
                      patch.object(socket.socket, 'recv_into', return_value=1) as recv):
                    for invalid in (bytearray(0), bytearray(probe._LIMIT + 1), b'x'):
                        with self.assertRaises(ValueError):
                            stream.read_into(invalid)
                    for invalid in (b'', bytes(probe._LIMIT + 1), bytearray(1)):
                        with self.assertRaises(ValueError):
                            client.write(invalid)
                    send.assert_not_called()
                    recv.assert_not_called()
                    payload = bytes(probe._LIMIT)
                    self.assertEqual(client.write(payload), 2)
                    send.assert_called_once_with(payload)
                    buffer = bytearray(probe._LIMIT)
                    self.assertEqual(stream.read_into(buffer), 1)
                    recv.assert_called_once_with(buffer)

    def test_tcp_timeout_unwinds_both_connections(self):
        with probe._bound(self.listening, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            outbound = _NetworkPolicy(outbound=[listener.local])
            with self.assertRaises(TimeoutError), probe._connect(outbound, listener.local) as client:
                with probe._accept(server, listener) as stream:
                    with patch.object(socket.socket, 'recv_into', side_effect=TimeoutError) as recv:
                        stream.read_into(bytearray(1))
            recv.assert_called_once()
            self.assertEqual(stream._socket.fileno(), -1)
            self.assertEqual(client._socket.fileno(), -1)
            self.assertGreaterEqual(server.fileno(), 0)

    def test_tcp_denied_peer_closes_accepted_socket(self):
        with probe._bound(self.local, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            outbound = _NetworkPolicy(outbound=[listener.local])
            with probe._connect(outbound, listener.local):
                stream, peer = server.accept()
                with patch.object(socket.socket, 'accept', return_value=(stream, peer)):
                    with self.assertRaises(PermissionError), probe._accept(server, listener):
                        self.fail('unexpected accepted peer')
                self.assertEqual(stream.fileno(), -1)
                self.assertGreaterEqual(server.fileno(), 0)

    def test_datagram_helpers_reject_streams_before_io(self):
        with probe._bound(self.listening, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            outbound = _NetworkPolicy(outbound=[listener.local])
            with probe._connect(outbound, listener.local), probe._accept(server, listener) as stream:
                with patch.object(socket.socket, 'sendto') as send, patch.object(socket.socket, 'recvfrom') as recv:
                    with self.assertRaises(PermissionError):
                        probe._send_datagram(stream._socket, outbound, listener.local, b'x')
                    with self.assertRaises(PermissionError):
                        probe._receive_datagram(stream._socket, listener)
                    send.assert_not_called()
                    recv.assert_not_called()

    def test_udp_checks_each_destination_and_each_sender(self):
        with probe._bound(self.local, endpoint(0), socket.SOCK_DGRAM) as (client, source):
            policy = _NetworkPolicy(local=self.local.local, peers=[source.local])
            with probe._bound(policy, endpoint(0), socket.SOCK_DGRAM) as (server, listener):
                outbound = _NetworkPolicy(outbound=[listener.local])
                with patch.object(socket.socket, 'sendto') as send:
                    with self.assertRaises(PermissionError):
                        probe._send_datagram(client, outbound.restrict(self.local), listener.local, b'no')
                    send.assert_not_called()
                with probe._bound(self.local, endpoint(0), socket.SOCK_DGRAM) as (other, _):
                    self.assertEqual(probe._send_datagram(other, outbound, listener.local, b'no'), 2)
                    with self.assertRaises(PermissionError):
                        probe._receive_datagram(server, listener)
                for data in (b'', b'\x00\xff', bytes(probe._LIMIT)):
                    self.assertEqual(probe._send_datagram(client, outbound, listener.local, data), len(data))
                    self.assertEqual(probe._receive_datagram(server, listener), (source.local, data))
                oversize = bytes(probe._LIMIT + 1)
                with self.assertRaises(ValueError):
                    probe._send_datagram(client, outbound, listener.local, oversize)
                # The trusted fixture can inject an out-of-contract packet.
                self.assertEqual(client.sendto(oversize, server.getsockname()), len(oversize))
                with self.assertRaises(ValueError):
                    probe._receive_datagram(server, listener)
                with self.assertRaises(PermissionError):
                    probe._receive_datagram(server, source)
        for sock in (client, server, other):
            self.assertEqual(sock.fileno(), -1)

    def test_resolved_tcp_uses_one_snapshot(self):
        with probe._bound(self.listening, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            remote = listener.local
            query = ('test.invalid', int.from_bytes(remote[-2:], 'big'))
            outbound = _NetworkPolicy(outbound=[remote])
            responses = iter([[remote], []])
            resolver = _Resolver([query], outbound, lambda *_: next(responses))
            with patch.object(socket, 'getaddrinfo', side_effect=AssertionError):
                with probe._connect_resolved(outbound, resolver, *query) as client:
                    with probe._accept(server, listener) as stream:
                        self.assertEqual(client.write(b'x'), 1)
                        buffer = bytearray(1)
                        self.assertEqual(stream.read_into(buffer), 1)
                        self.assertEqual(buffer, b'x')
                with self.assertRaises(LookupError), probe._connect_resolved(outbound, resolver, *query):
                    self.fail('unexpected reuse')

    def test_later_denied_answer_blocks_entire_connection(self):
        query = ('test.invalid', 80)
        for second in (bytes(15) + b'\x01\0P', b'\xc0\0\x02\x01\0P'):
            answers = [endpoint(80), second]
            policy = _NetworkPolicy(outbound=answers)
            resolver = _Resolver([query], policy, lambda *_: answers)
            caller = _NetworkPolicy(outbound=answers[:1]) if len(second) == 18 else policy
            with patch.object(socket, 'socket') as create:
                with self.assertRaises(PermissionError), probe._connect_resolved(caller, resolver, *query):
                    self.fail('unexpected connection')
                create.assert_not_called()

    def test_ipv6_wire_preserves_endpoint_and_rejects_flow_or_scope(self):
        wire = bytes(15) + b'\x01\xff\xff'
        self.assertEqual(probe._address(wire), ('::1', 65535))
        self.assertEqual(probe._wire(('::1', 65535, 0, 0)), wire)
        for extra in ((1, 0), (0, 1)):
            with self.assertRaises(PermissionError):
                probe._wire(('::1', 65535, *extra))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            with self.assertRaises(PermissionError):
                probe._send_datagram(sock, _NetworkPolicy(outbound=[wire]), wire, b'x')

    def test_ipv6_tcp_and_udp(self):
        address = bytes(15) + b'\x01'
        requested = address + bytes(2)
        grants = frozenset(address + port.to_bytes(2, 'big') for port in range(65536))
        policy = _NetworkPolicy(local=grants, peers=grants)
        with probe._bound(policy, requested, socket.SOCK_STREAM) as (server, listener):
            remote = listener.local
            outbound = _NetworkPolicy(outbound=[remote])
            with probe._connect(outbound, remote) as client:
                with probe._accept(server, listener) as stream:
                    self.assertEqual(client.write(b'6'), 1)
                    buffer = bytearray(1)
                    self.assertEqual(stream.read_into(buffer), 1)
                    self.assertEqual(buffer, b'6')
        with probe._bound(policy, requested, socket.SOCK_DGRAM) as (client, source):
            with probe._bound(policy, requested, socket.SOCK_DGRAM) as (server, listener):
                outbound = _NetworkPolicy(outbound=[listener.local])
                self.assertEqual(probe._send_datagram(client, outbound, listener.local, b'6'), 1)
                self.assertEqual(probe._receive_datagram(server, listener), (source.local, b'6'))

    def test_refused_connection_does_not_retry_other_answers(self):
        query = ('test.invalid', 80)
        answers = [endpoint(80), bytes(15) + b'\x01\0P']
        policy = _NetworkPolicy(outbound=answers)
        resolver = _Resolver([query], policy, lambda *_: answers)
        with patch.object(socket.socket, 'connect', side_effect=ConnectionRefusedError) as connect:
            with self.assertRaises(ConnectionRefusedError), probe._connect_resolved(policy, resolver, *query):
                self.fail('unexpected connection')
            connect.assert_called_once_with(('127.0.0.1', 80))

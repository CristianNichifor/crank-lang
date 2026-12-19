"""Bounded TCP and UDP probes, without DNS, external peers or worker threads."""
import socket
import unittest
from unittest.mock import patch

from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks import loopback_probe as probe


def endpoint(port):
    return b'\x7f\0\0\x01' + port.to_bytes(2, 'big')


class LoopbackProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Grant every possible ephemeral assignment before asking the OS.
        # Keep sockets open throughout the tests instead of racing a rebind.
        cls.local = _NetworkPolicy(local=(endpoint(port) for port in range(65536)))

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
            with patch.object(socket, 'socket', return_value=bound), patch.object(socket.socket, 'listen') as listen:
                with self.assertRaises(PermissionError), probe._bound(
                        _NetworkPolicy(local=[endpoint(0)]), endpoint(0), socket.SOCK_STREAM):
                    self.fail('assigned port was not granted')
                listen.assert_not_called()
            self.assertEqual(bound.fileno(), -1)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            with (patch.object(socket, 'socket', return_value=client),
                  patch.object(socket.socket, 'connect', side_effect=ConnectionRefusedError())):
                with self.assertRaises(ConnectionRefusedError), probe._connect(
                        _NetworkPolicy(outbound=[endpoint(80)]), endpoint(80)):
                    self.fail('unexpected connection')
            self.assertEqual(client.fileno(), -1)

    def test_tcp_peer_check_transfer_eof_and_cleanup(self):
        policy = _NetworkPolicy(local=self.local.local, peers=self.local.local)
        with probe._bound(policy, endpoint(0), socket.SOCK_STREAM) as (server, listener):
            remote = listener.local
            self.assertNotEqual(remote, endpoint(0))
            with probe._connect(_NetworkPolicy(outbound=[remote]), remote) as client:
                with probe._accept(server, listener) as stream:
                    self.assertEqual(stream.getpeername(), client.getsockname())
                    self.assertEqual(client.send(b'x'), 1)
                    self.assertEqual(stream.recv(1), b'x')
                    self.assertEqual(stream.send(b'y'), 1)
                    self.assertEqual(client.recv(1), b'y')
                self.assertEqual(stream.fileno(), -1)
                self.assertEqual(client.recv(1), b'')
            self.assertEqual(client.fileno(), -1)
        self.assertEqual(server.fileno(), -1)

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

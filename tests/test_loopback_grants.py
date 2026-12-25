"""One checked TCP pair per host grant, including failures and competing claims."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import copy
import socket
from threading import Event
import unittest
from unittest.mock import patch

from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks import loopback_probe as probe


def endpoint(port):
    return probe._LOOPBACK + port.to_bytes(2, 'big')


class LoopbackGrantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        addresses = [endpoint(port) for port in range(65536)]
        cls.policy = _NetworkPolicy(local=addresses, outbound=addresses, peers=addresses)

    def test_numeric_value_and_wrong_rights_cannot_open_sockets(self):
        mapped = bytes(10) + b'\xff\xff' + endpoint(1)
        with patch.object(socket, 'socket') as create, patch.object(socket, 'getaddrinfo') as lookup:
            for policy in (_NetworkPolicy(), _NetworkPolicy(peers=[endpoint(1)])):
                with self.assertRaises(PermissionError):
                    probe._DialGrant(policy, endpoint(1))
                with self.assertRaises(PermissionError):
                    probe._ListenGrant(policy, endpoint(0))
            with self.assertRaises(PermissionError):
                probe._DialGrant(_NetworkPolicy(local=[endpoint(1)]), endpoint(1))
            with self.assertRaises(PermissionError):
                probe._ListenGrant(_NetworkPolicy(outbound=[endpoint(0)]), endpoint(0))
            for wire in (bytes(6), b'\xc0\0\x02\x01\0\0', mapped[:-2] + bytes(2), endpoint(1)):
                policy = _NetworkPolicy(local=[wire, wire[-6:]])
                with self.assertRaises(PermissionError):
                    probe._ListenGrant(policy, wire)
            for wire in (bytes(5) + b'\x01', b'\xc0\0\x02\x01\0\x01', mapped, endpoint(0)):
                policy = _NetworkPolicy(outbound=[wire, wire[-6:]])
                with self.assertRaises(PermissionError):
                    probe._DialGrant(policy, wire)
            for value in (bytearray(endpoint(1)), 'localhost:80', b''):
                for grant in (probe._DialGrant, probe._ListenGrant):
                    with self.assertRaises(ValueError):
                        grant(self.policy, value)
            create.assert_not_called()
            lookup.assert_not_called()

    def test_grants_are_consumed_and_listener_is_closed_before_handoff(self):
        bind = probe._ListenGrant(self.policy, endpoint(0))
        self.assertFalse(bind._policy.outbound)
        with patch.object(socket, 'getaddrinfo', side_effect=AssertionError), bind.listen() as listener:
            server = listener._listener._server
            dial = probe._DialGrant(self.policy, listener.local)
            self.assertEqual(dial._policy, _NetworkPolicy(outbound=[listener.local]))
            with dial.dial() as client:
                local = client.local
                with listener.accept(local) as peer:
                    self.assertEqual(server.fileno(), -1)
                    self.assertEqual(peer.local, listener.local)
                    self.assertEqual(peer.write(b'x'), 1)
                    data = bytearray(1)
                    self.assertEqual(client.read_into(data), 1)
                    self.assertEqual(data, b'x')
                    with self.assertRaises(ValueError):
                        client.write(bytes(probe._LIMIT + 1))
            self.assertEqual(peer._socket.fileno(), -1)
            self.assertEqual(client._socket.fileno(), -1)
        with patch.object(socket, 'socket') as create:
            for attempt in (bind.listen(), dial.dial(), listener.accept(local)):
                with self.assertRaisesRegex(PermissionError, 'consumed'), attempt:
                    self.fail('unexpected reuse')
            create.assert_not_called()

    def test_ungranted_port_consumes_bind_and_closes_socket(self):
        bind = probe._ListenGrant(_NetworkPolicy(local=[endpoint(0)]), endpoint(0))
        with socket.socket() as server, patch.object(socket, 'socket', return_value=server) as create:
            with self.assertRaises(PermissionError), bind.listen():
                self.fail('unexpected assignment')
            self.assertEqual(server.fileno(), -1)
            with self.assertRaisesRegex(PermissionError, 'consumed'), bind.listen():
                self.fail('unexpected retry')
            create.assert_called_once()

    def test_racing_alias_cannot_retry_even_when_connect_fails(self):
        started, release = Event(), Event()

        def refuse(sock, target):
            started.set()
            self.assertTrue(release.wait(30))
            raise ConnectionRefusedError

        def attempt():
            with dial.dial():
                self.fail('unexpected connection')

        with probe._ListenGrant(self.policy, endpoint(0)).listen() as listener:
            dial = probe._DialGrant(self.policy, listener.local)
            alias = copy(dial)
            with (socket.socket() as stream, patch.object(socket.socket, 'connect', refuse),
                  patch.object(socket, 'socket', return_value=stream) as create, ThreadPoolExecutor(1) as pool):
                future = pool.submit(attempt)
                try:
                    self.assertTrue(started.wait(30))
                    with self.assertRaisesRegex(PermissionError, 'consumed'), alias.dial():
                        self.fail('second dial')
                finally:
                    release.set()
                with self.assertRaises(ConnectionRefusedError):
                    future.result(timeout=30)
                self.assertEqual(stream.fileno(), -1)
                with self.assertRaisesRegex(PermissionError, 'consumed'):
                    attempt()
                create.assert_called_once()
        self.assertEqual(listener._listener._server.fileno(), -1)

    def test_peer_denied_before_accept_and_no_retry(self):
        other_family = probe._LOOPBACK6 + b'\0\x01'
        policy = _NetworkPolicy(local=self.policy.local, peers=[other_family, endpoint(2)])
        for denied in (endpoint(1), other_family):
            with self.subTest(peer=denied), probe._ListenGrant(policy, endpoint(0)).listen() as listener:
                with patch.object(socket.socket, 'accept') as accept:
                    with self.assertRaises(PermissionError), listener.accept(denied):
                        self.fail('ungranted peer')
                    self.assertEqual(listener._listener._server.fileno(), -1)
                    with self.assertRaisesRegex(PermissionError, 'consumed'), listener.accept(endpoint(2)):
                        self.fail('second peer')
                    accept.assert_not_called()

    def test_wrong_queued_peer_and_socket_mismatch_release_stream(self):
        original = socket.socket.accept
        for mismatch in ('queued', 'getpeername', 'getsockname'):
            with self.subTest(mismatch=mismatch), probe._ListenGrant(self.policy, endpoint(0)).listen() as listener:
                with probe._DialGrant(self.policy, listener.local).dial() as client:
                    expected = client.local
                    if mismatch == 'queued':
                        # A different peer inside the same host policy must still fail.
                        expected = endpoint(2 if expected == endpoint(1) else 1)
                    accepted = []

                    def capture(server):
                        stream, peer = original(server)
                        accepted.append(stream)
                        if mismatch != 'queued':
                            # Substitute only the accepted socket's observed address.
                            faults.enter_context(patch.object(socket.socket, mismatch,
                                                              return_value=('127.0.0.1', 0)))
                        return stream, peer

                    with ExitStack() as faults, patch.object(socket.socket, 'accept', capture):
                        with self.assertRaises(PermissionError), listener.accept(expected):
                            self.fail('wrong peer or local endpoint')
                    self.assertEqual([s.fileno() for s in accepted], [-1])
                    self.assertEqual(listener._listener._server.fileno(), -1)

    def test_timeout_consumes_accept_and_closes_listener(self):
        with probe._ListenGrant(self.policy, endpoint(0)).listen() as listener:
            with patch.object(socket.socket, 'accept', side_effect=TimeoutError) as accept:
                with self.assertRaises(TimeoutError), listener.accept(endpoint(1)):
                    self.fail('unexpected connection')
                self.assertEqual(listener._listener._server.fileno(), -1)
                with self.assertRaisesRegex(PermissionError, 'consumed'), listener.accept(endpoint(1)):
                    self.fail('retry after timeout')
                accept.assert_called_once()

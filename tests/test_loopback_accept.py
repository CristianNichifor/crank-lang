"""Checked TCP accept, including cancellation before and after the OS handoff."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
import selectors
import socket
from threading import Event
import unittest
from unittest.mock import patch

from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks import loopback_probe as probe


def connect(listener):
    return probe._connect(_NetworkPolicy(outbound=[listener.local]), listener.local)


class LoopbackAcceptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        addresses = [b'\x7f\0\0\x01' + port.to_bytes(2, 'big') for port in range(65536)]
        cls.request = addresses[0]
        cls.policy = _NetworkPolicy(local=addresses, peers=addresses)

    def listening(self, policy=None):
        return probe._bound(policy or self.policy, self.request, socket.SOCK_STREAM)

    def test_ipv6_listener_accepts_only_checked_numeric_peer(self):
        address = bytes(15) + b'\x01'
        grants = [address + port.to_bytes(2, 'big') for port in range(65536)]
        policy = _NetworkPolicy(local=grants, peers=grants)
        with probe._bound(policy, grants[0], socket.SOCK_STREAM) as (server, listener):
            with connect(listener) as client, listener.cancellable_accept().accept() as peer:
                self.assertEqual(peer._socket.getpeername(), client._socket.getsockname())
                self.assertEqual(peer._socket.family, socket.AF_INET6)
            self.assertEqual(server.gettimeout(), probe._TIMEOUT)

    def test_expired_and_cancelled_waits_do_not_consume_a_peer(self):
        with self.listening() as (server, listener), connect(listener) as client:
            for invalid in (-1, True, 0.1):
                with self.assertRaises(ValueError):
                    listener.cancellable_accept(invalid)
            wait = listener.cancellable_accept(0)
            with patch.object(selectors, 'DefaultSelector') as selector:
                with self.assertRaises(probe._DeadlineExceeded), wait.accept():
                    self.fail('unexpected accept')
                wait.cancel()
                with self.assertRaises(CancelledError), wait.accept():
                    self.fail('unexpected accept')
                selector.assert_not_called()
            self.assertEqual(server.gettimeout(), probe._TIMEOUT)
            with listener.cancellable_accept().accept() as peer:
                self.assertEqual(client.write(b'a'), 1)
                buf = bytearray(1)
                self.assertEqual(peer.read_into(buf), 1)
                self.assertEqual(buf, b'a')
            self.assertEqual(peer._socket.fileno(), -1)

    def test_wait_cancels_and_refuses_overlapping_accepts(self):
        entered = Event()
        select = selectors.DefaultSelector.select

        def signal(selector, timeout):
            entered.set()
            return select(selector, timeout)

        def run():
            with wait.accept():
                self.fail('unexpected connection')

        with self.listening() as (server, listener), ThreadPoolExecutor(max_workers=1) as pool:
            wait = listener.cancellable_accept()
            with patch.object(selectors.DefaultSelector, 'select', signal):
                pending = pool.submit(run)
                self.assertTrue(entered.wait(30))
                with self.assertRaisesRegex(RuntimeError, 'busy'), probe._accept(server, listener):
                    self.fail('overlapping ordinary accept')
                with self.assertRaisesRegex(RuntimeError, 'busy'), listener.cancellable_accept().accept():
                    self.fail('overlapping cancellable accept')
                wait.cancel()
                with self.assertRaises(CancelledError):
                    pending.result(timeout=30)
            self.assertEqual(server.gettimeout(), probe._TIMEOUT)
            with connect(listener), probe._accept(server, listener):
                pass
        self.assertEqual(server.fileno(), -1)

    def test_ready_peer_survives_cancel_before_accept(self):
        with self.listening() as (server, listener), connect(listener):
            wait = listener.cancellable_accept()
            select = selectors.DefaultSelector.select

            def cancel_when_ready(selector, timeout):
                ready = select(selector, timeout)
                if ready:
                    wait.cancel()
                return ready

            with (patch.object(selectors.DefaultSelector, 'select', cancel_when_ready),
                  patch.object(socket.socket, 'accept') as accept):
                with self.assertRaises(CancelledError), wait.accept():
                    self.fail('cancelled peer was consumed')
                accept.assert_not_called()
            with probe._accept(server, listener):
                pass

    def test_completed_accept_wins_racing_cancel_for_permitted_peer(self):
        with self.listening() as (server, listener), connect(listener) as client:
            wait = listener.cancellable_accept()
            accept = socket.socket.accept

            def handoff(sock):
                result = accept(sock)
                wait.cancel()
                return result

            with patch.object(socket.socket, 'accept', handoff), wait.accept() as peer:
                self.assertEqual(peer._socket.getpeername(), client._socket.getsockname())
                self.assertEqual(peer._socket.gettimeout(), probe._TIMEOUT)
                self.assertEqual(server.gettimeout(), probe._TIMEOUT)
            with self.assertRaises(CancelledError), wait.accept():
                self.fail('signal should remain sticky')

    def test_denied_peer_closed_even_if_cancellation_races(self):
        denied = _NetworkPolicy(local=self.policy.local)
        with self.listening(denied) as (server, listener), connect(listener):
            wait = listener.cancellable_accept()
            accept = socket.socket.accept
            accepted = []

            def handoff(sock):
                stream, peer = accept(sock)
                accepted.append(stream)
                wait.cancel()
                return stream, peer

            with patch.object(socket.socket, 'accept', handoff):
                with self.assertRaises(PermissionError), wait.accept():
                    self.fail('denied peer was exposed')
            self.assertEqual([sock.fileno() for sock in accepted], [-1])
            self.assertEqual(server.gettimeout(), probe._TIMEOUT)
            self.assertGreaterEqual(server.fileno(), 0)

    def test_stale_readiness_keeps_original_deadline(self):
        with self.listening() as (server, listener), connect(listener):
            wait = listener.cancellable_accept(100_000_000)
            with (patch.object(probe, 'monotonic_ns', side_effect=[0, 0, 0, 1, 100_000_000]),
                  patch.object(socket.socket, 'accept', side_effect=BlockingIOError) as accept):
                with self.assertRaises(probe._DeadlineExceeded), wait.accept():
                    self.fail('unexpected peer')
                accept.assert_called_once()
            self.assertEqual(server.gettimeout(), probe._TIMEOUT)
            with probe._accept(server, listener):
                pass

    def test_host_timeout_and_closed_listener(self):
        with self.listening() as (server, listener):
            server.settimeout(0.01)
            wait = listener.cancellable_accept()
            with self.assertRaises(TimeoutError) as timeout, wait.accept():
                self.fail('unexpected peer')
            self.assertIs(type(timeout.exception), TimeoutError)
            self.assertEqual(server.gettimeout(), 0.01)
        with self.assertRaisesRegex(ValueError, 'closed'), wait.accept():
            self.fail('stale listener')

    def test_cleanup_if_restoring_listener_mode_fails(self):
        with self.listening() as (server, listener), connect(listener):
            accept = socket.socket.accept
            accepted = []

            def handoff(sock):
                stream, peer = accept(sock)
                accepted.append(stream)
                return stream, peer

            with (patch.object(socket.socket, 'accept', handoff),
                  patch.object(socket.socket, 'settimeout', side_effect=OSError('restore failed'))):
                with self.assertRaisesRegex(OSError, 'restore failed'), listener.cancellable_accept().accept():
                    self.fail('unexpected peer')
            self.assertEqual([sock.fileno() for sock in accepted], [-1])

    def test_rejects_mismatched_socket_and_local_endpoint(self):
        with self.listening() as (server, listener), self.listening() as (other, _):
            with patch.object(socket.socket, 'accept') as accept:
                with self.assertRaises(PermissionError), probe._accept(other, listener):
                    self.fail('wrong listener')
                with patch.object(socket.socket, 'getsockname', return_value=other.getsockname()):
                    with self.assertRaises(PermissionError), listener.cancellable_accept().accept():
                        self.fail('wrong socket address')
                accept.assert_not_called()

"""Cancellation and deadlines on checked loopback TCP connections."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
import selectors
import socket
from threading import Event
from time import monotonic_ns
import unittest
from unittest.mock import patch

from crank_lang.interpreter._network_policy import _NetworkPolicy
from tools.checks import loopback_probe as probe


class LoopbackReadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        addresses = [b'\x7f\0\0\x01' + port.to_bytes(2, 'big') for port in range(65536)]
        cls.request = addresses[0]
        cls.policy = _NetworkPolicy(local=addresses, peers=addresses)

    @contextmanager
    def pair(self):
        with probe._bound(self.policy, self.request, socket.SOCK_STREAM) as (server, listener):
            outbound = _NetworkPolicy(outbound=[listener.local])
            with probe._connect(outbound, listener.local) as client, probe._accept(server, listener) as peer:
                yield client, peer
                for connection in (client, peer):
                    if connection._socket.fileno() != -1:
                        self.assertEqual(connection._socket.gettimeout(), probe._TIMEOUT)

    def test_exact_read_joins_fragments_and_final_byte_wins_cancel(self):
        with self.pair() as (client, peer):
            reader = client.cancellable_reader(monotonic_ns() + 60_000_000_000)
            buf = bytearray(b'???')
            for byte in (b'a', b'\0', b'\xff', b'x'):
                self.assertEqual(peer.write(byte), 1)
            recv = socket.socket.recv_into

            def one_byte(stream, out):
                count = recv(stream, out, 1)
                if len(out) == 1:
                    reader.cancel()
                return count

            with patch.object(socket.socket, 'recv_into', one_byte):
                self.assertEqual(reader.read_exact_into(buf), 3)
            self.assertEqual(buf, b'a\0\xff')
            with self.assertRaises(CancelledError) as stopped:
                reader.read_exact_into(buf)
            self.assertEqual(stopped.exception.bytes_read, 0)
            self.assertEqual(client.read_into(buf), 1)
            self.assertEqual(buf, b'x\0\xff')

    def test_exact_read_reports_prefix_on_eof_and_releases_buffer(self):
        with self.pair() as (client, peer):
            reader = peer.cancellable_reader()
            for invalid in (bytearray(), bytearray(probe._LIMIT + 1), b'x'):
                with self.assertRaises(ValueError):
                    reader.read_exact_into(invalid)
            client.write(b'a')
            client.close()
            buf = bytearray(b'??')
            with self.assertRaises(EOFError) as eof:
                reader.read_exact_into(buf)
            self.assertEqual(eof.exception.bytes_read, 1)
            self.assertEqual(buf, b'a?')
            buf.extend(b'b')
            self.assertEqual(reader.read_into(buf), 0)

    def test_exact_read_cancel_preserves_prefix_and_queued_suffix(self):
        with self.pair() as (client, peer):
            reader = peer.cancellable_reader()
            buf = bytearray(b'??')
            client.write(b'a')
            client.write(b'b')
            recv = socket.socket.recv_into

            def first(stream, out):
                count = recv(stream, out, 1)
                reader.cancel()
                return count

            with patch.object(socket.socket, 'recv_into', first), self.assertRaises(CancelledError) as stopped:
                reader.read_exact_into(buf)
            self.assertEqual(stopped.exception.bytes_read, 1)
            self.assertEqual(buf, b'a?')
            self.assertEqual(peer.read_into(buf), 1)
            self.assertEqual(buf, b'b?')

    def test_exact_read_keeps_both_deadlines_across_fragments(self):
        for deadline, expected in ((2_000_000_000, probe._DeadlineExceeded), (None, TimeoutError)):
            with self.subTest(deadline=deadline), self.pair() as (client, peer):
                reader = client.cancellable_reader(deadline)
                buf = bytearray(b'??')
                peer.write(b'x')
                # Advance a running monotonic clock by the whole budget after
                # receiving the first byte, even on a fast loopback connection.
                start = monotonic_ns()
                offset = 0
                recv = socket.socket.recv_into

                def first(stream, out):
                    nonlocal offset
                    count = recv(stream, out, 1)
                    offset = deadline or int(probe._TIMEOUT * 1_000_000_000)
                    return count

                with (patch.object(probe, 'monotonic_ns', lambda: monotonic_ns() - start + offset),
                      patch.object(socket.socket, 'recv_into', first),
                      self.assertRaises(expected) as timeout):
                    reader.read_exact_into(buf)
                self.assertIs(type(timeout.exception), expected)
                self.assertEqual(timeout.exception.bytes_read, 1)
                self.assertEqual(buf, b'x?')

    def test_writer_checks_bounds_and_deadline_before_sending(self):
        with self.pair() as (client, peer):
            writer = client.cancellable_writer(0)
            with patch.object(socket.socket, 'send') as send:
                for invalid in (b'', bytes(probe._LIMIT + 1), bytearray(1)):
                    with self.assertRaises(ValueError):
                        writer.write(invalid)
                with self.assertRaises(probe._DeadlineExceeded):
                    writer.write(b'a')
                writer.cancel()
                with self.assertRaises(CancelledError):
                    writer.write(b'b')
                send.assert_not_called()
            self.assertEqual(client.cancellable_writer().write(b'c'), 1)
            buf = bytearray(1)
            self.assertEqual(peer.read_into(buf), 1)
            self.assertEqual(buf, b'c')

    def test_stale_writable_event_cannot_extend_deadline(self):
        with self.pair() as (client, peer):
            writer = client.cancellable_writer(100_000_000)
            with (patch.object(probe, 'monotonic_ns', side_effect=[0, 0, 0, 1, 100_000_000]),
                  patch.object(socket.socket, 'send', side_effect=BlockingIOError) as send):
                with self.assertRaises(probe._DeadlineExceeded):
                    writer.write(b'x')
                send.assert_called_once_with(b'x')
            self.assertEqual(client._socket.gettimeout(), probe._TIMEOUT)
            client.close()
            self.assertEqual(peer.read_into(bytearray(1)), 0)
            with self.assertRaisesRegex(ValueError, 'closed'):
                writer.write(b'y')

    def test_partial_send_wins_cancel_and_is_never_replayed(self):
        with self.pair() as (client, peer):
            writer = client.cancellable_writer()
            send = socket.socket.send

            def partial(stream, data):
                count = send(stream, data[:1])
                writer.cancel()
                return count

            with patch.object(socket.socket, 'send', partial):
                self.assertEqual(writer.write(b'ab'), 1)
                with self.assertRaises(CancelledError):
                    writer.write(b'b')
            client.close()
            buf = bytearray(2)
            self.assertEqual(peer.read_into(buf), 1)
            self.assertEqual(buf, b'a\0')
            self.assertEqual(peer.read_into(buf), 0)

    def test_write_all_joins_real_short_sends_and_final_byte_wins_cancel(self):
        with self.pair() as (client, peer):
            writer = client.cancellable_writer()
            send = socket.socket.send
            fragments = []

            def partial(stream, data):
                fragments.append(data)
                count = send(stream, data[:1])
                if len(data) == 1:
                    writer.cancel()
                return count

            with patch.object(socket.socket, 'send', partial):
                self.assertEqual(writer.write_all(b'a\0\xff'), 3)
                with self.assertRaises(CancelledError) as stopped:
                    writer.write_all(b'd')
            self.assertEqual(fragments, [b'a\0\xff', b'\0\xff', b'\xff'])
            self.assertEqual(stopped.exception.bytes_written, 0)
            client.close()
            with peer._socket.makefile('rb') as response:
                self.assertEqual(response.read(), b'a\0\xff')

    def test_write_all_reports_prefix_after_cancel_deadline_or_write_failure(self):
        for failure, expected in (
                ('cancel', CancelledError), ('deadline', probe._DeadlineExceeded),
                ('error', BrokenPipeError), ('zero', ConnectionError)):
            with self.subTest(failure=failure), self.pair() as (client, peer):
                deadline = 2_000_000_000
                start = monotonic_ns()
                offset = 0
                writer = client.cancellable_writer(deadline)
                send = socket.socket.send
                fragments = []

                def partial(stream, data):
                    nonlocal offset
                    fragments.append(data)
                    if len(fragments) == 1:
                        count = send(stream, data[:1])
                        if failure == 'cancel':
                            writer.cancel()
                        elif failure == 'deadline':
                            offset = deadline
                        return count
                    if failure == 'error':
                        raise BrokenPipeError
                    return 0

                with (patch.object(probe, 'monotonic_ns', lambda: monotonic_ns() - start + offset),
                      patch.object(socket.socket, 'send', partial),
                      self.assertRaises(expected) as stopped):
                    writer.write_all(b'ab')
                self.assertEqual(stopped.exception.bytes_written, 1)
                self.assertEqual(fragments, [b'ab'] if failure in ('cancel', 'deadline') else [b'ab', b'b'])
                self.assertEqual(client._socket.gettimeout(), probe._TIMEOUT)
                self.assertEqual(client.cancellable_writer().write_all(b'b'), 1)
                client.close()
                with peer._socket.makefile('rb') as response:
                    self.assertEqual(response.read(), b'ab')

    def test_busy_stream_refuses_overlapping_transfers_and_close(self):
        with self.pair() as (client, peer):
            writer = client.cancellable_writer()
            reader = client.cancellable_reader()

            def ready(selector, timeout):
                for call in (client.close, lambda: client.write(b'a'),
                             lambda: client.read_into(bytearray(1)),
                             lambda: reader.read_into(bytearray(1)),
                             lambda: writer.write(b'b')):
                    with self.assertRaisesRegex(RuntimeError, 'busy'):
                        call()
                writer.cancel()
                return [True]

            with patch.object(selectors.DefaultSelector, 'select', ready):
                with self.assertRaises(CancelledError):
                    writer.write(b'c')
            self.assertEqual(client._socket.gettimeout(), probe._TIMEOUT)
            self.assertEqual(client.write(b'd'), 1)
            buf = bytearray(1)
            self.assertEqual(peer.read_into(buf), 1)
            self.assertEqual(buf, b'd')

    def test_deadline_and_host_timeout_leave_stream_usable(self):
        with self.pair() as (client, peer):
            buf = bytearray(b'???')
            reader = client.cancellable_reader(monotonic_ns() + 10_000_000)
            with self.assertRaises(probe._DeadlineExceeded):
                reader.read_into(buf)
            self.assertEqual(client._socket.gettimeout(), probe._TIMEOUT)
            peer._socket.settimeout(0.01)
            with self.assertRaises(TimeoutError) as timeout:
                peer.cancellable_reader(monotonic_ns() + 60_000_000_000).read_into(buf)
            self.assertIs(type(timeout.exception), TimeoutError)
            self.assertEqual(peer._socket.gettimeout(), 0.01)
            peer._socket.settimeout(probe._TIMEOUT)
            self.assertEqual(buf, b'???')
            self.assertEqual(peer.write(b'x'), 1)
            self.assertEqual(client.read_into(buf), 1)
            self.assertEqual(buf, b'x??')

    def test_sticky_cancellation_wakes_waiting_read(self):
        entered = Event()
        select = selectors.DefaultSelector.select

        def wait(selector, timeout):
            entered.set()
            return select(selector, timeout)

        with self.pair() as (client, peer), ThreadPoolExecutor(max_workers=1) as pool:
            reader = peer.cancellable_reader()
            buf = bytearray(b'??')
            with patch.object(selectors.DefaultSelector, 'select', wait):
                pending = pool.submit(reader.read_into, buf)
                self.assertTrue(entered.wait(30))
                with self.assertRaisesRegex(RuntimeError, 'busy'):
                    peer.cancellable_writer().write(b'x')
                reader.cancel()
                with self.assertRaises(CancelledError):
                    pending.result(timeout=30)
            self.assertEqual(client.write(b'a'), 1)
            with self.assertRaises(CancelledError):
                reader.read_into(buf)
            self.assertEqual(buf, b'??')
            self.assertEqual(peer.read_into(buf), 1)
            self.assertEqual(buf, b'a?')

    def test_cancellation_then_deadline_take_priority_over_ready_data(self):
        with self.pair() as (client, peer):
            buf = bytearray(b'?')
            client.write(b'b')
            reader = peer.cancellable_reader(0)
            reader.cancel()
            with patch.object(selectors, 'DefaultSelector') as selector:
                with self.assertRaises(CancelledError):
                    reader.read_into(buf)
                selector.assert_not_called()
            # Time passes while waiting. The post-readiness check must precede recv.
            with patch.object(probe, 'monotonic_ns', side_effect=[10, 10, 10, 100_000_010]):
                with self.assertRaises(probe._DeadlineExceeded):
                    peer.cancellable_reader(100_000_010).read_into(buf)
            self.assertEqual(buf, b'?')
            self.assertEqual(peer.cancellable_reader().read_into(buf), 1)
            self.assertEqual(buf, b'b')

    def test_cancel_during_readiness_check_preserves_pending_data(self):
        with self.pair() as (client, peer):
            buf = bytearray(b'?')
            reader = peer.cancellable_reader()
            client.write(b'd')
            select = selectors.DefaultSelector.select

            def cancel_when_ready(selector, timeout):
                ready = select(selector, timeout)
                if ready:
                    reader.cancel()
                return ready

            with patch.object(selectors.DefaultSelector, 'select', cancel_when_ready):
                with self.assertRaises(CancelledError):
                    reader.read_into(buf)
            self.assertEqual(buf, b'?')
            self.assertEqual(peer.read_into(buf), 1)
            self.assertEqual(buf, b'd')

    def test_completed_read_wins_racing_cancel_and_zero_means_eof(self):
        with self.pair() as (client, peer):
            buf = bytearray(b'??')
            reader = peer.cancellable_reader()
            client.write(b'x')
            client.close()
            recv = socket.socket.recv_into

            def receive(stream, out):
                count = recv(stream, out)
                reader.cancel()
                return count

            with patch.object(socket.socket, 'recv_into', receive):
                self.assertEqual(reader.read_into(buf), 1)
            self.assertEqual(buf, b'x?')
            with self.assertRaises(CancelledError):
                reader.read_into(buf)
            self.assertEqual(peer.cancellable_reader().read_into(buf), 0)
            self.assertEqual(buf, b'x?')

    def test_stale_readiness_does_not_restart_the_budget(self):
        with self.pair() as (client, peer):
            buf = bytearray(b'?')
            client.write(b'c')
            with (patch.object(probe, 'monotonic_ns', side_effect=[0, 0, 0, 1, int(probe._TIMEOUT * 1e9)]),
                  patch.object(socket.socket, 'recv_into', side_effect=BlockingIOError) as recv):
                with self.assertRaises(TimeoutError):
                    peer.cancellable_reader().read_into(buf)
                recv.assert_called_once()
            self.assertEqual(buf, b'?')
            self.assertEqual(peer.read_into(buf), 1)
            self.assertEqual(buf, b'c')

    def test_borrow_cannot_outlive_connection_or_bypass_bounds(self):
        with self.pair() as (client, peer):
            with patch.object(socket, 'socket') as create:
                for deadline in (-1, True, 0.5):
                    with self.assertRaises(ValueError):
                        peer.cancellable_reader(deadline)
                reader = peer.cancellable_reader()
                for invalid in (bytearray(), bytearray(probe._LIMIT + 1), b'x'):
                    with self.assertRaises(ValueError):
                        reader.read_into(invalid)
                peer.close()
                with self.assertRaisesRegex(ValueError, 'closed'):
                    reader.read_into(bytearray(1))
                with self.assertRaisesRegex(ValueError, 'closed'):
                    peer.cancellable_reader()
                create.assert_not_called()

"""Exact guest transfers over granted pipes, including short reads and writes."""
from pathlib import Path
import socket
import unittest
from unittest.mock import Mock, call, patch

from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked
from test_connected_stream import launch, pair, receive

GUEST = Path(__file__).resolve().parent / 'fixtures/stream-net-exact.crk'


class ExactTransferTests(unittest.TestCase):
    def test_fragmented_transfers_and_failure_progress(self):
        program = checked(GUEST)
        for reads, writes, status in (
                ([b'a', b'bc', b'd'], [1, 2, 1], 0),
                ([b''], [], 10),
                ([b'ab', b''], [], 12),
                ([b'a', OSError()], [], 21),
                ([b'abcd'], [2, OSError()], 32),
                ([b'abcd'], [3, 0], 33)):
            with self.subTest(status=status):
                reader, writer = Mock(), Mock()
                reader.read.side_effect = reads
                writer.write.side_effect = writes
                vm = Interpreter(program, self.fail)
                vm.network_grant = (reader, writer)
                self.assertEqual(vm.run(), status)
                self.assertEqual(reader.read.call_count, len(reads))
                self.assertEqual(writer.write.call_count, len(writes))
                reader.close.assert_called_once_with()
                writer.close.assert_called_once_with()
                if status == 0:
                    self.assertEqual(reader.read.call_args_list, [call(4), call(3), call(1)])
                    self.assertEqual(writer.write.call_args_list, [call(b'abcd'), call(b'bcd'), call(b'd')])

    def test_deadline_between_short_transfers_preserves_progress(self):
        program = checked(GUEST.with_name('stream-net-deadline.crk'))
        for on_read, status in ((True, 20), (False, 42)):
            with self.subTest(on_read=on_read):
                vm = Interpreter(program, self.fail)
                reader, writer = Mock(), Mock()
                vm.network_grant = (reader, writer)
                vm.monotonic_ns = Mock(return_value=0)

                def read(size):
                    if on_read:
                        vm.monotonic_ns.return_value = 10
                        return b'ab'
                    return b'abcd'

                def write(data):
                    vm.monotonic_ns.return_value = 10
                    return 2

                reader.read.side_effect = read
                writer.write.side_effect = write
                def completed(stream, payload, writing, deadline, clock):
                    self.assertEqual(deadline, 10)
                    self.assertEqual(clock(), 0)
                    return stream.write(payload) if writing else stream.read(payload)

                with patch('crank_lang.interpreter._network_wait.transfer', completed):
                    self.assertEqual(vm.run(), status)
                reader.read.assert_called_once_with(4)
                if on_read:
                    writer.write.assert_not_called()
                else:
                    writer.write.assert_called_once_with(b'abcd')
                reader.close.assert_called_once_with()
                writer.close.assert_called_once_with()

    def test_both_hosts_echo_a_binary_frame(self):
        for backend in ('interpreter', 'native'):
            with self.subTest(backend=backend), pair() as (stream, peer, name):
                with launch(stream, name, backend, GUEST, network=True) as host:
                    try:
                        peer.sendall(b'\x00\r\n\xff')
                        self.assertEqual(receive(peer, 4), b'\x00\r\n\xff')
                        peer.shutdown(socket.SHUT_WR)
                        out, err = host.communicate(timeout=15)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    finally:
                        if host.poll() is None:
                            host.kill()

    def test_partial_frame_at_peer_eof_is_reported_without_echo(self):
        for backend in ('interpreter', 'native'):
            with self.subTest(backend=backend), pair() as (stream, peer, name):
                with launch(stream, name, backend, GUEST, network=True) as host:
                    stream.close()
                    try:
                        peer.sendall(b'\x00\xff')
                        peer.shutdown(socket.SHUT_WR)
                        out, err = host.communicate(timeout=15)
                        self.assertEqual((host.returncode, out, err), (12, b'', b''))
                        self.assertEqual(peer.recv(1), b'')
                    finally:
                        if host.poll() is None:
                            host.kill()

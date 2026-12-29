"""Interpreter FIFO deadlines with a scripted clock and no descriptors."""
import io
import select
import stat
import sys
import unittest
from unittest.mock import Mock, call, patch

from crank_lang.interpreter import os_dirs
from crank_lang.interpreter.runtime import Interpreter


@unittest.skipUnless(sys.platform == "linux", "Linux FIFO token waits")
class InterpreterFifoDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.vm = Mock()
        self.vm.expr.side_effect = lambda value: value
        self.into = bytearray(b"xyz")
        self.info = self.enterContext(patch("os.fstat", return_value=Mock(st_mode=stat.S_IFIFO)))
        self.poller = self.enterContext(patch("select.poll")).return_value
        self.read = self.enterContext(patch("os.read", return_value=b"a"))
        self.queued = self.enterContext(patch("fcntl.ioctl"))
        self.blocking = self.enterContext(patch("os.set_blocking"))

    def dispatch(self, ticks, token=4_000_007):
        # The default token expires at 2,000,001 ns.
        self.vm.monotonic_ns.side_effect = ticks
        args = [12, Mock(children=[self.into]), token]
        self.vm.checker.call_parts.return_value = ("host_file_read_cancel", args)
        result = Interpreter.dispatch_call(self.vm, Mock(attrs={}))
        self.blocking.assert_not_called()
        return result

    def test_expiry_after_readiness_preserves_destination_and_uses_original_deadline(self):
        self.poller.poll.side_effect = [InterruptedError(), [], [(12, select.POLLIN)]]
        self.assertEqual(self.dispatch([0, 0, 1_000_000, 2_000_000, 2_000_001]), -2)
        self.assertEqual(self.poller.poll.call_args_list, [call(3), call(2), call(1)])
        self.assertEqual(self.into, b"xyz")
        self.read.assert_not_called()

    def test_interrupted_read_repolls_and_keeps_a_short_result(self):
        self.poller.poll.return_value = [(12, select.POLLIN)]
        self.read.side_effect = [InterruptedError(), b"a"]
        self.assertEqual(self.dispatch([0, 0, 1, 2_000_000, 2_000_000]), 1)
        self.assertEqual(self.poller.poll.call_args_list, [call(3), call(1)])
        self.assertEqual(self.into, b"ayz")

    def test_hangup_does_not_read_from_an_idle_replacement_writer(self):
        self.poller.poll.return_value = [(12, select.POLLHUP)]
        self.assertEqual(self.dispatch([0, 0, 1, 2]), 0)
        self.queued.assert_called_once()
        self.read.assert_not_called()
        self.assertEqual(self.into, b"xyz")

    def test_queued_data_precedes_eof_unless_query_reaches_deadline(self):
        def pending(fd, command, size):
            size[0] = 1

        self.queued.side_effect = pending
        self.poller.poll.return_value = [(12, select.POLLHUP | select.POLLIN)]
        self.assertEqual(self.dispatch([0, 0, 1, 2_000_001]), -2)
        self.read.assert_not_called()
        self.assertEqual(self.dispatch([0, 0, 1, 2]), 1)
        self.assertEqual(self.into, b"ayz")

    def test_expiry_during_interrupted_metadata_or_queue_query(self):
        self.info.side_effect = [InterruptedError()]
        self.assertEqual(self.dispatch([0, 2_000_001]), -2)
        self.poller.poll.assert_not_called()
        self.info.side_effect = None
        self.poller.poll.return_value = [(12, select.POLLHUP)]
        self.queued.side_effect = [InterruptedError()]
        self.assertEqual(self.dispatch([0, 0, 1, 2_000_001]), -2)
        self.read.assert_not_called()
        self.assertEqual(self.into, b"xyz")

    def test_read_failure_retains_its_status_and_empty_reads_skip_the_wait(self):
        self.poller.poll.return_value = [(12, select.POLLIN)]
        self.read.side_effect = OSError("read failed")
        self.assertEqual(self.dispatch([0, 0, 1]), -1)
        self.assertEqual(self.into, b"xyz")
        self.into.clear()
        self.assertEqual(self.dispatch([]), 0)
        self.read.assert_called_once_with(12, 3)

    def test_fixed_clock_and_ordinary_file_do_not_poll(self):
        self.assertEqual(self.dispatch([], token=8), 1)
        self.info.assert_not_called()
        self.info.return_value.st_mode = stat.S_IFREG
        self.assertEqual(self.dispatch([0, 0]), 1)
        self.poller.poll.assert_not_called()
        self.read.assert_called_with(12, 3)

    def test_expiry_after_metadata_and_after_interrupted_file_read(self):
        self.info.return_value.st_mode = stat.S_IFREG
        self.assertEqual(self.dispatch([0, 2_000_001]), -2)
        self.read.assert_not_called()
        self.read.side_effect = InterruptedError()
        self.assertEqual(self.dispatch([0, 1, 2_000_001]), -2)
        self.read.assert_called_once_with(12, 3)
        self.assertEqual(self.into, b"xyz")

    def stdin(self, timed=True):
        args = [Mock(children=[self.into])]
        name = "host_stdin_read"
        if timed:
            args.append(9)  # expires at 2 ns
            name += "_cancel"
        self.vm.checker.call_parts.return_value = (name, args)
        return Interpreter.dispatch_call(self.vm, Mock(attrs={}))

    def test_cli_stdin_timeout_and_retry_after_mixed_reads(self):
        stream = Mock(spec=io.BufferedReader)
        stream.fileno.return_value = 0
        os_dirs.attach_stdin_pipe(self.vm, stream)
        self.read.side_effect = [b"a", b"b", b"cd", b"e"]
        self.assertEqual(self.stdin(timed=False), 1)
        self.assertEqual(self.vm.input_reader(3), b"bcd")
        self.poller.poll.return_value = [(0, select.POLLIN)]
        self.vm.monotonic_ns.side_effect = [0, 0, 2, 0, 0, 1]
        self.assertEqual(self.stdin(), -2)
        self.assertEqual(self.into, b"ayz")
        self.assertEqual(self.stdin(), 1)
        self.assertEqual(self.into, b"eyz")
        self.assertEqual(self.read.call_args_list, [call(0, 3), call(0, 3), call(0, 2), call(0, 3)])
        self.blocking.assert_not_called()

    def test_cli_stdin_reads_to_eof_and_skips_empty_wait(self):
        stream = Mock(spec=io.BufferedReader)
        stream.fileno.return_value = 0
        os_dirs.attach_stdin_pipe(self.vm, stream)
        self.read.side_effect = [b"hi", b""]
        self.assertEqual(self.vm.input_reader(10), b"hi")
        self.into.clear()
        self.assertEqual(self.stdin(), 0)
        self.poller.poll.assert_not_called()
        self.vm.monotonic_ns.assert_not_called()

    def test_other_inputs_keep_the_supplied_reader(self):
        self.vm.timed_input = None
        self.vm.stream_reader.return_value = b"q"
        os_dirs.attach_stdin_pipe(self.vm, io.BytesIO(b"embedded"))
        stream = Mock(spec=io.BufferedReader)
        stream.fileno.return_value = 0
        self.info.return_value.st_mode = stat.S_IFREG
        os_dirs.attach_stdin_pipe(self.vm, stream)
        self.assertEqual(self.stdin(), 1)
        self.assertEqual(self.into, b"qyz")
        self.vm.stream_reader.assert_called_once_with(3)
        self.read.assert_not_called()
        self.poller.poll.assert_not_called()

"""Interpreter FIFO deadlines with a scripted clock and no descriptors."""
import select
import stat
import sys
import unittest
from unittest.mock import Mock, call, patch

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
        self.assertEqual(self.dispatch([0]), 1)
        self.poller.poll.assert_not_called()
        self.read.assert_called_with(12, 3)

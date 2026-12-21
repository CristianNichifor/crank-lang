"""Exercise Windows batch pipe semantics even on builders without Windows."""
from contextlib import contextmanager
import errno
import io
import threading
import unittest
from unittest.mock import Mock, patch

from tools.connected_stream import run


class WindowsBatchTests(unittest.TestCase):
    def setUp(self):
        self.batch = run.EndpointBatch(['127.0.0.1:8000', '127.0.0.1:8001'], None)
        self.child = Mock()
        self.child.wait.return_value = 0
        self.stream = Mock()
        self.stream.recv.return_value = b'abc'
        self.replies = bytearray()

    def serve(self, data, write=None, timeout=5):
        source = io.BytesIO(data)
        self.child.stdout.read.side_effect = source.read

        def available():
            if source.tell() == len(data):
                raise BrokenPipeError()
            return 2

        def short_write(chunk):
            self.replies.extend(chunk[:1])
            return 1

        @contextmanager
        def connect(peer, policy, budget):
            try:
                yield self.stream
            finally:
                self.stream.close()

        self.child.stdin.write.side_effect = write or short_write
        with (patch.object(run, 'os') as platform,
              patch.object(run, '_pipe_available', return_value=available),
              patch.object(run, 'select', spec=[]),
              patch.object(run, 'outbound_stream', side_effect=connect) as self.connect):
            platform.name = 'nt'
            try:
                return self.batch.serve(self.child, timeout)
            finally:
                platform.set_blocking.assert_not_called()

    def test_released_guest_needs_no_error_reply(self):
        closed = Mock(side_effect=OSError(errno.EINVAL, 'Invalid argument'))
        with self.assertRaisesRegex(PermissionError, 'missing batch request'):
            self.serve(b'', closed)
        closed.assert_not_called()
        self.connect.assert_not_called()
        self.child.stdin.close.assert_called_once()
        self.child.wait.assert_called_once()

    def test_closed_reply_pipe_preserves_the_original_denial(self):
        closed = Mock(side_effect=OSError(errno.EINVAL, 'Invalid argument'))
        with self.assertRaisesRegex(PermissionError, 'differs from next grant'):
            self.serve(self.batch.grants[1].frame(), closed)
        closed.assert_called_once_with(b'\x01')
        self.connect.assert_not_called()
        self.child.stdin.close.assert_called_once()
        self.child.wait.assert_called_once()

    def test_fragmented_pipe_and_short_replies_retain_order(self):
        first, second = [g.frame() for g in self.batch.grants]
        self.assertEqual(self.serve(first + b'\x03\0\x03\x05' + second + b'\x05'), 0)
        self.assertEqual(self.replies, b'\0\0\0\x03abc' + bytes(7))
        self.assertEqual(self.stream.close.call_count, 2)
        self.assertEqual([call.args[0] for call in self.connect.call_args_list],
                         [g.peer for g in self.batch.grants])
        self.child.kill.assert_not_called()

    def test_partial_reply_ends_the_batch_without_status_or_retry(self):
        def stalled(chunk):
            if len(self.replies) >= 2:
                return 0
            self.replies.extend(chunk[:1])
            return 1

        first, second = [g.frame() for g in self.batch.grants]
        with self.assertRaisesRegex(BrokenPipeError, 'no progress'):
            self.serve(first + b'\x03\0\x03\x05' + second, stalled)
        self.assertEqual(self.replies, bytes(2))
        self.assertEqual(self.child.stdin.write.call_count, 3)
        self.child.stdin.close.assert_called_once()
        self.stream.close.assert_called_once()
        self.connect.assert_called_once()
        self.child.kill.assert_not_called()

    def test_early_watchdog_wakeup_rechecks_deadline_and_allows_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), patch.object(run, 'time') as clock:
                clock.monotonic.side_effect = [10, 10.75, 11]
                event = Mock(spec=threading.Event)
                event.is_set.return_value = False
                event.wait.side_effect = [False, cancel]
                child = Mock()
                run._expire_batch(child, 11, event)
                self.assertEqual([call.args[0] for call in event.wait.call_args_list], [1, 0.25])
                if cancel:
                    child.kill.assert_not_called()
                else:
                    child.kill.assert_called_once_with()

    def test_blocked_pipe_released_by_expiry_and_watchdog_joined(self):
        stopped = threading.Event()
        workers = []

        def blocked(chunk):
            if not stopped.wait(5):
                self.fail('blocking write outlived session watchdog')
            raise BrokenPipeError()

        def kill():
            workers.append(threading.current_thread())
            stopped.set()

        self.child.kill.side_effect = kill
        with self.assertRaisesRegex(TimeoutError, 'deadline expired'):
            self.serve(self.batch.grants[0].frame(), blocked, timeout=0.25)
        self.child.kill.assert_called_once()
        self.assertFalse(workers[0].is_alive())
        self.stream.close.assert_called_once()
        self.child.stdin.write.assert_called_once()
        self.child.stdin.close.assert_called_once()
        self.connect.assert_called_once()
        with self.assertRaisesRegex(PermissionError, 'consumed'):
            self.batch.serve(self.child, 5)


class GuestDirectoryTests(unittest.TestCase):
    def test_windows_mapping_disappears_after_exit(self):
        for code in (5, 32, 33, 145):
            locked = PermissionError('program.exe')
            locked.winerror = code
            with self.subTest(code=code), patch.object(run.tempfile, 'TemporaryDirectory') as factory, \
                    patch.object(run.time, 'sleep') as sleep:
                cleanup = factory.return_value.cleanup
                cleanup.side_effect = [locked, locked, None]
                with self.assertRaisesRegex(TimeoutError, 'batch deadline expired'):
                    with run.guest_directory():
                        raise TimeoutError('batch deadline expired')
                self.assertEqual(cleanup.call_count, 3)
                self.assertEqual(sleep.call_count, 2)

    def test_persistent_failure_reports_both_errors_without_retrying_session(self):
        locked = PermissionError('program.exe')
        locked.winerror = 5
        with patch.object(run.tempfile, 'TemporaryDirectory') as factory, patch.object(run.time, 'sleep') as sleep:
            factory.return_value.cleanup.side_effect = locked
            with self.assertRaisesRegex(OSError, 'batch deadline expired.*program.exe'):
                with run.guest_directory():
                    raise TimeoutError('batch deadline expired')
            self.assertLess(sum(c.args[0] for c in sleep.call_args_list), 1)

    def test_other_errors_fail_immediately(self):
        with patch.object(run.tempfile, 'TemporaryDirectory') as factory, patch.object(run.time, 'sleep') as sleep:
            factory.return_value.cleanup.side_effect = OSError('disk error')
            with self.assertRaisesRegex(OSError, 'disk error'):
                with run.guest_directory():
                    pass
            sleep.assert_not_called()

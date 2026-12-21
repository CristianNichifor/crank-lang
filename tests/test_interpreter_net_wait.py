"""Interpreter network grant pipes stay usable after interrupted exact I/O."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

from crank_lang.interpreter._network_wait import transfer
from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked


@contextmanager
def pipe():
    r, w = os.pipe()
    with os.fdopen(r, 'rb', buffering=0) as reader, os.fdopen(w, 'wb', buffering=0) as writer:
        yield reader, writer


class NetworkWaitTests(unittest.TestCase):
    def test_idle_read_after_a_partial_frame_retains_progress(self):
        fixture = Path(__file__).parent / 'fixtures' / 'stream-net-deadline.crk'
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'main.crk'
            source.write_text(fixture.read_text().replace('from_nanos(10)', 'from_nanos(300000000)'))
            vm = Interpreter(checked(source), self.fail)
            with pipe() as (reader, stalled), pipe() as (_, writer):
                vm.network_grant = reader, writer
                stalled.write(b'ab')
                # A regression to a blocking read must fail rather than hang CI.
                release = threading.Timer(5, stalled.close)
                release.start()
                try:
                    self.assertEqual(vm.run(), 20)
                    self.assertFalse(stalled.closed)
                    self.assertTrue(reader.closed and writer.closed)
                finally:
                    release.cancel()
                    release.join()

    def test_full_pipe_deadline_does_not_duplicate_a_prefix(self):
        clock = time.monotonic_ns
        with pipe() as (reader, writer):
            release = threading.Timer(5, reader.close)
            release.start()
            try:
                sent = 0
                deadline = clock() + 200_000_000
                while True:
                    count = transfer(writer, b'x' * 4096, True, deadline, clock)
                    if count is None:
                        break
                    self.assertGreater(count, 0)
                    sent += count
                self.assertGreater(sent, 0)
                self.assertGreaterEqual(clock(), deadline)
                self.assertFalse(reader.closed)
                if os.name == 'posix':
                    self.assertTrue(os.get_blocking(writer.fileno()))
                writer.close()
                self.assertEqual(reader.read(), b'x' * sent)
            finally:
                release.cancel()
                release.join()

    def test_expired_deadline_does_not_consume_buffered_input(self):
        with pipe() as (reader, writer):
            writer.write(b'test')
            writer.close()
            self.assertIsNone(transfer(reader, 4, False, 10, lambda: 10))
            self.assertEqual(transfer(reader, 4, False, 10, lambda: 0), b'test')
            self.assertEqual(transfer(reader, 4, False, 10, lambda: 0), b'')

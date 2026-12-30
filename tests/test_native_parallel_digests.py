"""Concurrent links share only successful tool reads within a build."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build as native


class ParallelToolDigestTests(unittest.TestCase):
    def test_links_racing_for_the_same_linker_read_it_once(self):
        seen = native._ToolDigests()
        waiting = threading.Event()
        lock = seen.lock

        class ObservedLock:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    waiting.set()
                    lock.acquire()

            def __exit__(self, *exc):
                lock.release()

        seen.lock = ObservedLock()

        def read(path):
            self.assertTrue(waiting.wait(timeout=5))
            return "linker bytes"

        with patch.object(native, "digest_file", side_effect=read) as digest, ThreadPoolExecutor(2) as pool:
            program = pool.submit(native.tool_digest, Path("ld"), seen)
            library = pool.submit(native.tool_digest, "ld", seen)
            self.assertEqual(program.result(), "linker bytes")
            self.assertEqual(library.result(), "linker bytes")
        digest.assert_called_once_with("ld")

    def test_failure_does_not_poison_a_retry_and_next_build_reads_again(self):
        seen = native._ToolDigests()
        with patch.object(native, "digest_file", side_effect=[OSError, "first", "replacement"]):
            with self.assertRaises(OSError):
                native.tool_digest("ld", seen)
            self.assertEqual(native.tool_digest("ld", seen), "first")
            self.assertEqual(native.tool_digest("ld", native._ToolDigests()), "replacement")

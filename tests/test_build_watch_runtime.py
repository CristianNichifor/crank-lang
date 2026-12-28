"""Native watch follows the C runtime that the backend actually reads."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.c import backend, runtime_files
from crank_lang.tooling import check_watch
from crank_lang.tooling.build_watch import Rounds


class RuntimeWatchTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name).resolve()
        patch = mock.patch.object(runtime_files, "ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.header = self.root / "c_runtime.h"
        self.header.write_bytes(b"one\r\n")
        self.emitter = object.__new__(backend.CBackend)

    def test_only_selected_headers_wake_watcher_and_retired_inputs_drop_out(self):
        watch = Rounds(None, None)
        stack = self.root / "c_stack_watch.h"
        stack.write_text("stack")
        power = self.root / "c_pow5_tables.h"
        power.write_text("table")
        formatter = self.root / "c_float_ryu.h"
        formatter.write_text("helper")
        text = backend.FLOAT_FORMATTER_MARKER + " */\n"
        with watch.files:
            self.assertEqual(self.emitter.runtime_text("c_runtime.h"), "one\n")
            self.assertEqual(backend.stack_watch_source(), "stack")
            self.assertEqual(backend.include_float_formatter(text, False), "")
        self.assertEqual(set(watch.files.held), {str(self.header), str(stack)})
        power.write_text("new table")
        self.assertFalse(watch.files.changed(read=True))
        stack.write_text("new stack")
        self.assertEqual(set(watch.files.changed()), {str(stack)})
        with watch.files:
            self.assertEqual(backend.include_float_formatter(text, True), "new tablehelper")
        self.assertEqual(set(watch.files.held), {str(power), str(formatter)})
        stack.unlink()
        self.header.unlink()
        self.assertFalse(watch.files.changed(read=True))
        formatter.unlink()
        self.assertEqual(set(watch.files.changed()), {str(formatter)})

    def test_missing_header_can_be_repaired_and_reader_is_restored_on_error(self):
        watch = Rounds(None, None)
        self.header.unlink()
        with self.assertRaises(FileNotFoundError), watch.files:
            self.emitter.runtime_text("c_runtime.h")
        self.assertIsNone(runtime_files.reader.get())
        self.assertFalse(watch.files.changed())
        self.header.write_text("new")
        self.assertEqual(set(watch.files.changed()), {str(self.header)})
        with watch.files:
            self.assertEqual(self.emitter.runtime_text("c_runtime.h"), "new")
        self.assertFalse(watch.changed_during_round())

    def test_directory_in_place_of_header_waits_for_repair(self):
        watch = Rounds(None, None)
        self.header.unlink()
        self.header.mkdir()
        with self.assertRaises(OSError), watch.files:
            self.emitter.runtime_text("c_runtime.h")
        self.assertFalse(watch.changed_during_round())
        self.header.rmdir()
        self.header.write_text("repaired")
        self.assertEqual(set(watch.files.changed()), {str(self.header)})

    def test_header_capture_and_poll_use_the_same_stamp_precision(self):
        watch = Rounds(None, None)
        stamp = check_watch.stamp
        with mock.patch.object(check_watch, "stamp", lambda path: (seen := stamp(path)) and seen[:4]):
            with watch.files:
                self.assertEqual(self.emitter.runtime_text("c_runtime.h"), "one\n")
            self.assertFalse(watch.changed_during_round())
            self.header.write_bytes(b"two\r\n")
            self.assertIn(str(self.header), watch.changed_during_round())

    def test_publication_rechecks_consumed_bytes_even_with_a_frozen_stamp(self):
        for incremental in (False, True):
            with self.subTest(incremental=incremental):
                watch = Rounds(None, None, incremental=incremental)
                watch.used_incremental = incremental
                self.header.write_bytes(b"one")
                with watch.files:
                    self.assertEqual(self.emitter.runtime_text("c_runtime.h"), "one")
                    observed = watch.files.held[str(self.header)][0]
                    self.header.write_bytes(b"two")
                    with mock.patch.object(check_watch, "stamp", return_value=observed):
                        self.assertFalse(watch.files.changed())
                        with self.assertRaisesRegex(ValueError, "file changed"):
                            watch.install([], self.root)
                        self.assertEqual(set(watch.changed_during_round()), {str(self.header)})

    def test_a_repeated_read_of_two_versions_rejects_both(self):
        watch = Rounds(None, None)
        with watch.files:
            self.assertEqual(self.emitter.runtime_text("c_runtime.h"), "one\n")
            self.header.write_text("two")
            self.assertEqual(self.emitter.runtime_text("c_runtime.h"), "two")
            self.assertEqual(set(watch.changed_during_round()), {str(self.header)})
            self.header.write_bytes(b"one\r\n")
            self.assertEqual(set(watch.changed_during_round()), {str(self.header)})
        with watch.files:
            self.assertEqual(self.emitter.runtime_text("c_runtime.h"), "one\n")
        self.assertFalse(watch.changed_during_round())

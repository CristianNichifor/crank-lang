"""applications/table_store on the interpreter, which is the slowest way to run it."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from table_store_cases import Interpreted, Store, oracle  # noqa: E402


class TableStoreInterpreterTests(Store, unittest.TestCase):
    def test_every_command_and_the_same_bytes(self): self.every_command("interpreter")

    def test_failed_window_read_retries_only_the_requested_page(self):
        from crank_lang.interpreter import os_dirs

        app = Interpreted()
        self.file.write_bytes(b"".join(self.window_fixture()))
        read_at = os_dirs.read_at
        page = oracle.PAGE

        def interrupted(handle, capacity, position):
            if position == page and capacity == 4 * page:
                return bytes(256)
            if position == page + 256:
                raise OSError("read interrupted after overwriting part of a frame")
            return read_at(handle, capacity, position)

        with patch.object(os_dirs, "read_at", interrupted):
            result = app.run(("--scan-window", "4", "t.db", "scan", "t", "--limit", "1"), b"", self.root)
        self.assertEqual(result, (0, b"a\tv\n", b"table_store: leaf window fills=1 fetched=1 used=1 wasted=0 retries=1\n"))

    def test_auto_window_groups_only_consecutive_siblings_and_can_retry(self):
        from crank_lang.interpreter import os_dirs

        app = Interpreted()
        original = b"".join(self.window_fixture())
        self.file.write_bytes(original)
        page = oracle.PAGE
        read_at = os_dirs.read_at
        requests = []

        def observe(handle, capacity, position):
            if page <= position <= 5 * page and capacity >= page:
                requests.append((position // page, capacity // page))
                if interrupt and capacity > page:
                    raise OSError("group interrupted")
            return read_at(handle, capacity, position)

        rows = oracle.scan(oracle.Reading(original).tables[b"t"])
        for interrupt in (False, True):
            with self.subTest(interrupt=interrupt), patch.object(os_dirs, "read_at", observe):
                requests.clear()
                result = app.run(("--scan-window", "auto", "t.db", "scan", "t"), b"", self.root)
                expected = [(1, 1), (3, 1), (2, 1), (4, 2)]
                if interrupt:
                    expected.extend([(4, 1), (5, 1)])
                self.assertEqual(requests, expected)
                stats = (f"table_store: leaf window fills={4 + interrupt} fetched=5 "
                         f"used=5 wasted=0 retries={int(interrupt)}\n").encode()
                self.assertEqual(result, (0, rows, stats))
                self.assertEqual(self.file.read_bytes(), original)

    def test_failed_open_leaves_the_previous_compaction_stage_untouched(self):
        app = Interpreted()
        stage = self.root / "t.db.new"
        stage.write_bytes(b"unfinished")
        self.assertEqual(app.run(("t.db", "compact"), b"", self.root)[0], 2)
        self.assertEqual(stage.read_bytes(), b"unfinished")

    def test_compaction_never_truncates_a_stage_linked_to_the_open_store(self):
        app = Interpreted()
        stage = self.root / "t.db.new"
        self.assertEqual(app.run(("t.db", "put", "t", "k", "v"), b"", self.root), (0, b"", b""))
        old = self.root / "old"
        try:
            old.hardlink_to(self.file)
            stage.hardlink_to(self.file)
        except OSError as error:
            self.skipTest(f"hard links unavailable: {error}")
        before = old.read_bytes()
        self.assertEqual(app.run(("t.db", "compact"), b"", self.root), (0, b"", b""))
        self.assertEqual(old.read_bytes(), before)
        self.assertFalse(stage.exists())
        self.assertEqual(app.run(("t.db", "dump"), b"", self.root), (0, b"put\tt\tk\tv\n", b""))

    def test_interrupted_batch_reports_the_incomplete_line_and_rolls_back(self):
        app = Interpreted()
        words = ("--memory", "1", "t.db", "batch")
        saved = b"put\tt\tk\told\n"
        self.assertEqual(app.run(words, saved, self.root), (0, b"", b""))
        chunks = iter([b"put\tt\tk\tnew\nput\tt", b"\tx\tpartial"])

        def interrupted(size):
            data = next(chunks, None)
            if data is None:
                raise OSError("input interrupted")
            self.assertLessEqual(len(data), size)
            return data

        result = app.run(words, b"", self.root, stream_reader=interrupted)
        self.assertEqual(result, (2, b"", b"table_store: line 2: input read failed\n"
                                          b"table_store: nothing of the batch was kept\n"))
        self.assertEqual(app.run(("t.db", "dump"), b"", self.root), (0, saved, b""))


if __name__ == "__main__":
    unittest.main()

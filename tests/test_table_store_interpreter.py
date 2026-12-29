"""applications/table_store on the interpreter, which is the slowest way to run it."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from table_store_cases import Interpreted, Store  # noqa: E402


class TableStoreInterpreterTests(Store, unittest.TestCase):
    def test_every_command_and_the_same_bytes(self): self.every_command("interpreter")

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

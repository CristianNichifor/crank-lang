"""applications/table_store on the interpreter, which is the slowest way to run it."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from table_store_cases import Interpreted, Store  # noqa: E402


class TableStoreInterpreterTests(Store, unittest.TestCase):
    def test_every_command_and_the_same_bytes(self): self.every_command("interpreter")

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

"""File handling after crank fix has verified a rewrite."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.fix_rules import Place
from crank_lang.tooling.source_fixes import FileFix, fix


class FixRecovery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.first = Path(folder.name) / "first.crk"
        self.second = Path(folder.name) / "second.crk"

    def rewrite(self, edit, **options):
        for path in (self.first, self.second):
            path.write_bytes(b"fn main() { print(123) }\r\n")

        def verified(result):
            result.done = [Place("syntax", 1, [])]
            result.text = "fn main() {}\n"
            if result.path == self.first:
                edit(self.first)
            return result

        output = []
        with patch.object(FileFix, "run", verified):
            status = fix("syntax", [self.first, self.second], out=lambda text, **kw: output.append(text), **options)
        return status, output

    def test_conflict_skips_one_file_and_counts_only_successful_writes(self):
        for saved in (b"fn main() { print(456) }\r\n", b"fn main() { print(123) }\n"):
            with self.subTest(saved=saved):
                status, output = self.rewrite(lambda path: path.write_bytes(saved))
                self.assertEqual(self.first.read_bytes(), saved)
                self.assertEqual(status, 2)
                self.assertIn(str(self.first), output[0])
                self.assertIn("changed", output[0])
                self.assertIn("rerun", output[0])
                self.assertEqual(self.second.read_bytes(), b"fn main() {}\r\n")
                self.assertEqual(output[-1], "2 file(s): 1 place(s) in 1 rewritten, 0 left unchanged (E816), 1 refused")

    def test_removed_source_is_not_recreated(self):
        status, output = self.rewrite(Path.unlink)
        self.assertFalse(self.first.exists())
        self.assertEqual(status, 2)
        self.assertIn(str(self.first), output[0])
        self.assertIn("rewritten", output[1])

    def test_preview_never_opens_for_writing(self):
        for mode, expected in (("check", 1), ("diff", 0)):
            with self.subTest(mode=mode), patch.object(FileFix, "write") as write:
                status, _ = self.rewrite(lambda path: None, **{mode: True})
                self.assertEqual(status, expected)
                write.assert_not_called()

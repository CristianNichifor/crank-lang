"""c_string spells every byte as the per-byte rule does, and emitted trap sites keep that spelling."""
import os
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend, LINE_MARK, c_string
from crank_lang.backends.shared.backend_ops import report_path
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

PROGRAM = """fn at(values: []i32, index: usize) -> i32 { return values[index] }
fn main() {
    let values = [2]i32 { 1, 2 }
    print(at(view(values), 1), "why?? \\"q\\" \\\\ caf\u00e9")
}
"""


def reference(text):
    """The rule itself, one byte at a time."""
    return '"' + ''.join(chr(c) if 32 <= c < 127 and chr(c) not in '\\"?' else f"\\{c:03o}"
                         for c in text.encode("utf-8")) + '"'


class CStringEscape(unittest.TestCase):
    def test_every_code_point_below_two_bytes_and_each_utf8_length(self):
        for text in [chr(c) for c in range(0x100)] + ["\u07ff", "\u0800", "\uffff", "\U0010ffff"]:
            self.assertEqual(c_string(text), reference(text), repr(text))

    def test_plain_text_is_its_own_spelling(self):
        for text in ("", "main.crk:3:14", "/tmp/a b/c-d_e.crk:120:7", "E101", "index out of bounds"):
            self.assertEqual(c_string(text), '"' + text + '"')
            self.assertEqual(c_string(text), reference(text))

    def test_mixed_text(self):
        for text in ('??=', 'a"b', "a\\b", "tab\there", "line\nbreak", "caf\u00e9/\u65e5\u672c.crk:1:1",
                     "x" + LINE_MARK + "y", "\x7f", "~ ", "?" * 64, "plain then \U0001f600"):
            self.assertEqual(c_string(text), reference(text), repr(text))
        self.assertEqual(c_string("a?\0"), '"a\\077\\000"')
        self.assertNotIn(LINE_MARK, c_string(LINE_MARK))
        self.assertNotIn("??", c_string("??/"))

    def test_lone_surrogate_is_still_refused(self):
        with self.assertRaises(UnicodeEncodeError):
            c_string("\ud800")

    def emitted(self, folder):
        entry = Path(folder) / "main.crk"
        entry.write_text(PROGRAM, encoding="utf-8")
        _, checker, diagnostics, _ = ModuleLoader().load(entry)
        self.assertEqual(diagnostics, [])
        backend = CBackend(lower(checker), profile="hosted")
        backend.report_traps()
        backend.debug_lines = True
        source, _ = backend.generate()
        return str(entry.resolve()), source, backend

    def test_trap_sites_and_line_files_keep_the_escaped_path(self):
        with tempfile.TemporaryDirectory() as root:
            names = ["plain", "spaces and \u00e9"]
            if os.name != "nt":  # Windows forbids question marks and quotes in filenames.
                names.append('odd ?? \u00e9"q')
            for name in names:
                folder = Path(root) / name
                folder.mkdir()
                path, source, backend = self.emitted(folder)
                self.assertNotIn(LINE_MARK, source)
                self.assertIn(f"#line 1 {reference(path)}", source)
                self.assertIn("UNI_AT(" + reference(report_path(path) + ":1:58") + ")", source)
                self.assertIn(reference('why?? "q" \\ caf\u00e9'), source)
                self.assertNotIn("??", source.replace("\\077", ""))
                self.assertEqual([name for _, name in backend.line_files.values()], [reference(path)])
                again = self.emitted(folder)[1]
                self.assertEqual(source, again)


if __name__ == "__main__":
    unittest.main()

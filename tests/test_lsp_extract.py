"""Extraction respects checked evaluation order, types and open documents."""

import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


class ExtractTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name).resolve() / "main.crk"
        self.file.touch()
        self.uri = self.file.as_uri()
        self.server = Server(io.BytesIO())

    def request(self, text, selected, only=None):
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": self.uri, "text": text}}})
        path = str(self.file)
        lines = self.server.analysis(path).line_index(path)
        start = text.index(selected)
        return self.server.handle({"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.uri}, "range": self.server._range(lines, start, start + len(selected)),
            "context": {"diagnostics": [], "only": only}}})

    def apply(self, source, selected, only):
        action, = self.request(source, selected, only)
        self.assertEqual(action["kind"], "refactor.extract")
        edit, = action["edit"]["changes"][self.uri]
        self.assertEqual(self.server.documents[str(self.file)], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.uri}, "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
        analysis = self.server.analysis(str(self.file))
        self.assertFalse(any(analysis.grouped.values()))
        return self.server.documents[str(self.file)]

    def test_preserves_narrow_type_indent_and_line_endings(self):
        source = "fn f(extracted: u8) -> u8 {\r\n    let t = (extracted + 1) * 2\r\n    return t\r\n}\r\n"
        self.assertEqual(self.apply(source, "extracted + 1", ["refactor"]),
                         source.replace("let t = (extracted + 1)",
                                        "let extracted1: u8 = extracted + 1\r\n    let t = (extracted1)"))

    def test_complete_comparison_in_return(self):
        source = "fn greater(a: i32) -> bool {\n    return a > 0\n}\n"
        self.assertEqual(self.apply(source, "a > 0", ["refactor.extract"]),
                         source.replace("return a > 0", "let extracted: bool = a > 0\n    return extracted"))

    def test_uses_unsaved_imports_and_only_replaces_one_occurrence(self):
        dep = self.file.with_name("dep.crk")
        dep.touch()
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": dep.as_uri(), "text": "pub fn n() -> i32 { return 1 }"}}})
        source = "import dep.{n}\nfn f() -> i32 {\n    let a = n()\n    return (a + 1) * (a + 1)\n}\n"
        edited = self.apply(source, "(a + 1)", None)
        self.assertIn("return extracted * (a + 1)", edited)
        self.assertEqual(dep.read_text(), "")

    def test_rejects_reordering_loans_and_partial_selections(self):
        for body, selected in [
            ("return a / b + (a + 1)", "a + 1"),
            ("return a + b * 3", "a + b"),
            ("return a + b", "a"),
            ("return a + b", ""),
            ("return a + b", "a +"),
            ("return a + read(ref b)", "a + read(ref b)"),
            ("if b != 0 and a / b > 1 { return a }\n    return b", "a / b"),
        ]:
            with self.subTest(body=body, selected=selected):
                source = "fn read(v: ref i32) -> i32 { return v }\nfn f(a: i32, b: i32) -> i32 {\n    " + body + "\n}"
                self.assertEqual(self.request(source, selected), [])

    def test_ownership_check_and_only_filter(self):
        source = "fn f(a: i32) -> i32 {\n    return a + 1\n}\n"
        self.assertEqual(self.request(source, "a + 1", ["quickfix"]), [])
        source = ('import "base:cleanup"\ntype File { bytes: Buffer(u8) }\n'
                  'impl cleanup.MustConsume for File {}\nfn unused(file: File) {}\n' + source)
        self.assertEqual(self.request(source, "a + 1"), [])

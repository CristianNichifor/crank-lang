"""Checked slice-argument quick fixes on the current open documents."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


FIRST = "fn first(comptime T: Type, items: []T) -> T { return items[0] }\n"
SHOW = "fn show(bytes: []u8) { print(bytes.len) }\n"


class ViewArgumentActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.path, self.uri = str(self.entry), self.entry.as_uri()
        self.server = Server(io.BytesIO())

    def open(self, file, source):
        file.touch()
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": file.as_uri(), "text": source}}})

    def request(self, source, code):
        self.open(self.entry, source)
        analysis = self.server.analysis(self.path)
        error, = analysis.grouped[self.path]
        self.assertEqual(error.code, code)
        current = self.server._diagnostic(analysis.line_index(self.path), error, analysis)
        point = current["range"]["start"]
        return {"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.uri}, "range": {"start": point, "end": point},
            "context": {"diagnostics": [current], "only": ["quickfix"]}}}

    def check_fix(self, source, code, name):
        request = self.request(source, code)
        action, = self.server.handle(request)
        diagnostic, = request["params"]["context"]["diagnostics"]
        self.assertEqual(action["title"], "Wrap argument in view")
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], [diagnostic])
        replacement = f"view({name})"
        span = diagnostic["range"]
        self.assertEqual(action["edit"]["changes"], {self.uri: [{"range": span, "newText": replacement}]})
        self.assertEqual(self.server.documents[self.path], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.uri}, "contentChanges": [{"range": span, "text": replacement}]}})
        before, _, after = source.rpartition(name)
        self.assertEqual(self.server.documents[self.path], before + replacement + after)
        self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
        self.assertEqual(self.server.handle(request), [])

    def test_str_with_unicode_crlf_and_unsaved_import(self):
        api = self.entry.with_name("api.crk")
        api.write_text("pub fn show(bytes: str) {}")
        self.open(api, "pub " + SHOW)
        self.check_fix('import api.{show}\r\nfn main() { let word = "🌿" show(word) }\r\n', "E103", "word")

    def test_generic_array_preserves_nested_call_and_comment(self):
        self.check_fix(FIRST + "fn main() { let xs = [2]i32 { 1, 2 } print(first( // keep\n xs)) }",
                       "E360", "xs")

    def test_refuse_new_alias(self):
        source = ("fn poke(comptime T: Type, a: []T, b: mut []T) { b[0] = a[0] }\n"
                  "fn main() { mut x = [2]u8 { 1, 2 } poke(x, mut x) }")
        request = self.request(source, "E360")
        edited = source.replace("poke(x,", "poke(view(x),")
        checked = self.server.analyse_overlay(self.path, {self.path: edited})
        self.assertIn("E112", [d.code for d in checked.grouped[self.path]])
        self.assertEqual(self.server.handle(request), [])

    def test_refuse_assignment_and_unrelated_type_mismatch_before_recheck(self):
        for source in ('fn main() { let word = "hi" let bytes: []u8 = word }',
                       SHOW + "fn main() { let n = 1 show(n) }"):
            with self.subTest(source=source):
                request = self.request(source, "E103")
                with patch.object(self.server, "analyse_overlay") as check:
                    self.assertEqual(self.server.handle(request), [])
                    check.assert_not_called()

    def test_stale_diagnostic_and_incomplete_check(self):
        request = self.request(SHOW + 'fn main() { let word = "hi" show(word) }', "E103")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.server.handle(request), [])
        request["params"]["context"]["diagnostics"][0]["message"] = "old diagnostic"
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.server.handle(request), [])
            check.assert_not_called()

"""A mutation can request an edit to the specific local declaration it uses."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


class MutableBindingActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        entry = Path(directory.name).resolve() / "main.crk"
        entry.touch()
        self.path, self.uri = str(entry), entry.as_uri()
        self.server = Server(io.BytesIO())

    def send(self, method, **params):
        return self.server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": self.uri}, **params}})

    def request(self, source, before=None):
        self.send("didOpen", textDocument={"uri": self.uri, "text": before or source})
        if before:
            self.send("didChange", contentChanges=[{"text": source}])
        analysis = self.server.analysis(self.path)
        error, = analysis.grouped[self.path]
        self.assertEqual(error.code, "E110")
        current = self.server._diagnostic(analysis.line_index(self.path), error, analysis)
        return {"range": current["range"], "context": {"diagnostics": [current], "only": ["quickfix"]}}

    def check_fix(self, source, declaration, *, before=None):
        request = self.request(source, before)
        action, = self.send("codeAction", **request)
        self.assertEqual(action["title"], "Make local binding mutable")
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], request["context"]["diagnostics"])
        offset = source.index(declaration)
        lines = self.server.analysis(self.path).line_index(self.path)
        span = self.server._range(lines, offset, offset + 3)
        self.assertEqual(action["edit"]["changes"], {self.uri: [{"range": span, "newText": "mut"}]})
        self.assertEqual(self.server.documents[self.path], source)
        self.send("didChange", contentChanges=[{"range": span, "text": "mut"}])
        self.assertEqual(self.server.documents[self.path], source[:offset] + "mut" + source[offset + 3:])
        self.send("didSave")
        self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
        self.assertEqual(self.send("codeAction", **request), [])

    def test_shadowed_assignment_preserves_comment_and_unicode(self):
        self.check_fix('fn main() { let x = 1 if true { print("🌿") let // keep\r\n'
                       '    x: i32 = 2 x += 3 } print(x) }', "let // keep")

    def test_declaration_relocated_by_an_unsaved_edit(self):
        self.check_fix("fn main() { let x = 1 if true { let x = 2 x = 3 } }", "let x = 2",
                       before="fn main() { mut x = 1 if true { x = 3 } }")

    def test_explicit_mut_argument(self):
        self.check_fix("fn bump(n: mut i32) { n += 1 } fn main() { let count = 1 bump(mut count) }",
                       "let count")

    def test_field_and_index_target_the_storage(self):
        self.check_fix("type Item { n: i32 } fn main() { let items = [1]Item { Item { n: 1 } } "
                       "items[0].n = 2 }", "let items")

    def test_parameter_and_read_only_view_have_no_local_edit(self):
        for source in ("fn update(n: i32) { n += 1 }",
                       "fn main() { let xs = [1]u8 { 1 } let bytes = view(xs) bytes[0] = 2 }"):
            with self.subTest(source=source):
                request = self.request(source)
                with patch.object(self.server, "analyse_overlay") as check:
                    self.assertEqual(self.send("codeAction", **request), [])
                    check.assert_not_called()

    def test_live_borrow_excludes_mutation(self):
        source = "fn main() { let xs = [1]u8 { 1 } let bytes = view(xs) xs[0] = 2 print(bytes[0]) }"
        request = self.request(source)
        candidate = source.replace("let xs", "mut xs")
        overlay = self.server.analyse_overlay(self.path, {self.path: candidate})
        self.assertIn("E172", [d.code for d in overlay.grouped[self.path]])
        self.assertEqual(self.send("codeAction", **request), [])

    def test_stale_request_and_incomplete_ownership_check(self):
        request = self.request("fn main() { let x = 1 x = 2 }")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.send("codeAction", **request), [])
        self.send("didChange", contentChanges=[{"text": "fn main() { mut x = 1 x = 2 }"}])
        self.assertEqual(self.send("codeAction", **request), [])

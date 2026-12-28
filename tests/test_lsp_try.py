"""Checked try insertion at the start of the diagnosed call."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


LOAD = "error E { Oops } fn load() -> E!i32 { return 1 }\n"


class TryCallActions(unittest.TestCase):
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
        error, = [d for d in analysis.grouped[self.path] if d.code == code]
        current = self.server._diagnostic(analysis.line_index(self.path), error, analysis)
        return {"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.uri}, "range": current["range"],
            "context": {"diagnostics": [current], "only": ["quickfix"]}}}

    def check_fix(self, source, code, call):
        request = self.request(source, code)
        action, = self.server.handle(request)
        self.assertEqual(action["title"], "Propagate call error with try")
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], request["params"]["context"]["diagnostics"])
        offset = source.rindex(call)
        span = self.server._range(self.server.analysis(self.path).line_index(self.path), offset, offset)
        self.assertEqual(action["edit"]["changes"], {self.uri: [{"range": span, "newText": "try "}]})
        self.assertEqual(self.server.documents[self.path], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.uri}, "contentChanges": [{"range": span, "text": "try "}]}})
        self.assertEqual(self.server.documents[self.path], source[:offset] + "try " + source[offset:])
        self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
        self.assertEqual(self.server.handle(request), [])

    def test_qualified_statement_with_unicode_and_crlf(self):
        self.check_fix('import "core:io"\r\nfn main(host: Host) -> io.Error!void {\r\n'
                       '    with IO = stdio(host) { print("🌿") io.write_all("hello") }\r\n}\r\n',
                       "E151", "io.write_all")

    def test_typed_binding_uses_unsaved_signature(self):
        api = self.entry.with_name("api.crk")
        api.write_text("pub error E { Oops } pub fn load() -> i32 { return 1 }")
        self.open(api, "pub error E { Oops } pub fn load() -> E!i32 { return 1 }")
        self.check_fix("import api.{E, load}\nfn main() -> E!void { let n: i32 = load() print(n) }",
                       "E103", "load()")

    def test_included_error_return(self):
        self.check_fix(LOAD + "error U { include E, Other } fn main() -> U!i32 { return load() }",
                       "E103", "load()")

    def test_nested_argument_preserves_outer_call_and_comment(self):
        self.check_fix(LOAD + "fn show(n: i32) {} fn main() -> E!void { show( // keep\n load()) }",
                       "E103", "load()")

    def test_refuse_when_propagation_would_fail(self):
        for body in ("fn main() { load() }",
                     "error F { Other } fn main() -> F!void { load() }",
                     "fn main() -> E!void { load() missing() }"):
            with self.subTest(body=body):
                request = self.request(LOAD + body, "E151")
                self.assertEqual(self.server.handle(request), [])
                self.assertEqual(self.server.documents[self.path], LOAD + body)

    def test_stale_diagnostic_and_incomplete_check(self):
        request = self.request(LOAD + "fn main() -> E!void { load() }", "E151")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.server.handle(request), [])
        request["params"]["context"]["diagnostics"][0]["message"] = "stale"
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.server.handle(request), [])
            check.assert_not_called()

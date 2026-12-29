"""Checked corrections for calls mistakenly written as methods."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


class FunctionCallActions(unittest.TestCase):
    def request(self, source):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        entry = Path(directory.name).resolve() / "main.crk"
        entry.touch()
        self.uri, self.path = entry.as_uri(), str(entry)
        self.server = Server(io.BytesIO())
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": self.uri, "text": source}}})
        analysis = self.server.analysis(self.path)
        issue, = analysis.grouped[self.path]
        self.assertEqual(issue.code, "E295")
        diagnostic = self.server._diagnostic(analysis.line_index(self.path), issue, analysis)
        return {"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.uri}, "range": diagnostic["range"],
            "context": {"diagnostics": [diagnostic], "only": ["quickfix"]}}}

    def test_move_receiver_before_arguments_and_preserve_trivia(self):
        for params, body, args, expected in (
                ("a: i32", "a", "", "plus(x)"),
                ("a: i32, b: i32", "a + b", "// keep\r\n 4", "plus(x, // keep\r\n 4)")):
            source = (f"fn plus({params}) -> i32 {{ return {body} }}\r\n"
                      f'fn main() {{ let x = 1 print("🌿", x.plus({args})) }}')
            request = self.request(source)
            action, = self.server.handle(request)
            self.assertEqual(action["title"], "Call plus as a function")
            self.assertFalse(action.get("isPreferred"))
            self.assertEqual(self.server.documents[self.path], source)
            edit, = action["edit"]["changes"][self.uri]
            self.server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.uri},
                "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
            self.assertEqual(self.server.documents[self.path], source.replace(f"x.plus({args})", expected))
            self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
            self.assertEqual(self.server.handle(request), [])

    def test_refuse_wrong_type_missing_function_and_comment_in_prefix(self):
        for declaration, call in (("fn plus(a: bool) {}", "x.plus()"), ("", "x.plus()"),
                                  ("fn plus(a: i32) {}", "x. // preserve\n plus()")):
            request = self.request(declaration + "\nfn main() { let x = 1 " + call + " }")
            self.assertEqual(self.server.handle(request), [])

    def test_require_current_diagnostic_and_complete_recheck(self):
        request = self.request("fn plus(a: i32) {}\nfn main() { let x = 1 x.plus() }")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.server.handle(request), [])
        issue = request["params"]["context"]["diagnostics"][0]
        issue["message"] = "stale"
        issue["data"] = {"replacement": "old_name"}
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.server.handle(request), [])
            check.assert_not_called()

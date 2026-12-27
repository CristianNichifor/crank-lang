"""Lossless and deliberately narrow rewrites of unused catch bindings."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import LineIndex, Server


PREAMBLE = "error Problem { Invalid, Other }\nfn attempt() -> Problem!i32 { fail Problem.Other }\n"


class CatchActionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name).resolve() / "main.crk"
        self.file.touch()
        self.server = Server(io.BytesIO())
        self.document = {"uri": self.file.as_uri()}

    def request(self, source, needle="|why|", only=None, *, cursor=False, diagnostics=()):
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**self.document, "text": source}}})
        start = source.index(needle)
        selection = self.server._range(LineIndex(source), start, start if cursor else start + len(needle))
        return self.server.handle({"method": "textDocument/codeAction", "params": {
            "textDocument": self.document, "range": selection,
            "context": {"diagnostics": diagnostics, "only": only}}})

    def apply(self, source, *args, **kwargs):
        action, = [a for a in self.request(source, *args, **kwargs) if a["kind"] == "refactor.rewrite"]
        self.assertEqual(action["title"], "Simplify unused catch binding")
        edit, = action["edit"]["changes"][self.file.as_uri()]
        self.assertEqual(self.server.documents[str(self.file)], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": self.document, "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
        self.assertFalse(any(self.server.analysis(str(self.file)).grouped.values()))
        return self.server.documents[str(self.file)]

    def test_explicit_error_mapping_and_fixed_status(self):
        for result, statement in (("Problem!i32", "fail Problem.Invalid"), ("i32", "return 77")):
            with self.subTest(statement=statement):
                source = PREAMBLE + f"fn run() -> {result} {{\n    let n = attempt() catch |why| {{ {statement} }}\n    return n\n}}\n"
                self.assertEqual(self.apply(source, "catch", ["refactor"], cursor=True),
                                 source.replace(f"|why| {{ {statement} }}", statement))

    def test_loop_exits_and_bare_return(self):
        for statement in ("break", "continue", "return"):
            with self.subTest(statement=statement):
                handler = f"catch |why| {{ {statement} }}"
                source = PREAMBLE + "fn run() { while true { let x = attempt() " + handler + "\n print(x) } }"
                self.assertEqual(self.apply(source, handler), source.replace(handler, "catch " + statement))

    def test_utf16_multiline_selection_and_untouched_neighbour(self):
        source = (PREAMBLE + 'fn run() -> i32 {\n    print("🌿") let n = attempt() catch |why| { return 12 } // keep\n'
                  '    let m = attempt() catch |why| {\n        return 34\n    }\n    return n + m\n}\n').replace("\n", "\r\n")
        self.assertEqual(self.apply(source, "|why|", ["refactor.rewrite"]), source.replace("|why| { return 12 }", "return 12"))
        self.assertEqual(self.apply(source, "return 34"), source.replace("|why| {\r\n        return 34\r\n    }", "return 34"))

    def test_preserves_used_causes_comments_cleanup_and_expression_boundaries(self):
        for handler in ("{ fail why }", "{ print(1) return 7 }", "{ defer print(1) return 7 }",
                        "{ // keep\n return 7 }", "// keep\n { return 7 }", "7",
                        "{ return 7 } + 1", "{ return 7 }\n + 1", "{ return unknown }"):
            with self.subTest(handler=handler):
                source = PREAMBLE + f"fn run() -> Problem!i32 {{ return attempt() catch |why| {handler} }}\n"
                self.assertEqual(self.request(source, only=["refactor.rewrite"]), [])

    def test_only_filter_cursor_and_quickfix(self):
        source = PREAMBLE + "fn run() -> i32 { return attempt() catch |why| { return 0 } }\n"
        self.assertEqual(self.request(source, "attempt", ["refactor.rewrite"], cursor=True), [])
        self.assertEqual(self.request(source, only=["refactor.extract"]), [])
        suggestion = {"range": self.server._range(LineIndex(source), 0, 5), "data": {"replacement": "type"}}
        actions = self.request(source, only=["quickfix"], diagnostics=[suggestion])
        self.assertEqual([action["title"] for action in actions], ["Replace with type"])
        actions = self.request(source, diagnostics=[suggestion])
        self.assertEqual({action["kind"] for action in actions}, {"quickfix", "refactor.rewrite"})

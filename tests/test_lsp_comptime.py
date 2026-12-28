"""Checked removal of a complete leading block of explicit type arguments."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import LineIndex, Server


class ComptimeActionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name).resolve() / "main.crk"
        self.file.touch()
        self.server = Server(io.BytesIO())
        self.document = {"uri": self.file.as_uri()}

    def rewrite(self, source, call, discarded, *, cursor=False, only=None):
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**self.document, "text": source}}})
        if cursor:
            source = "// unsaved change\n" + source
            self.server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": self.document, "contentChanges": [{"text": source}]}})
        start = source.index(call)
        begin = start + call.index("(") + 1
        lines = LineIndex(source)
        selection = (self.server._range(lines, begin, begin) if cursor else
                     self.server._range(lines, start, start + len(call)))
        request = {"method": "textDocument/codeAction", "params": {
            "textDocument": self.document, "range": selection,
            "context": {"diagnostics": [], "only": only}}}
        action, = [a for a in self.server.handle(request) if a["kind"] == "refactor.rewrite"]
        self.assertEqual(action["title"], "Omit inferred comptime arguments")
        self.assertNotIn("isPreferred", action)
        edit, = action["edit"]["changes"][self.file.as_uri()]
        self.assertEqual(edit, {"range": self.server._range(lines, begin, begin + len(discarded)), "newText": ""})
        self.assertEqual(self.server.documents[str(self.file)], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": self.document, "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
        changed = self.server.documents[str(self.file)]
        self.assertEqual(changed, source.replace(call, call.replace(discarded, ""), 1))
        analysis = self.server.analyse_overlay(str(self.file), self.server.documents)
        self.assertFalse(any(analysis.grouped.values()))
        self.assertIsNotNone(analysis._lowered())
        request["params"]["range"] = self.server._range(LineIndex(changed), start, start)
        self.assertFalse([a for a in self.server.handle(request) if a["kind"] == "refactor.rewrite"])

    def test_select_one_call_among_multiple_specializations(self):
        source = ('fn keep(comptime T: Type, x: T) -> T { return x }\r\n'
                  'fn main() { let x = 1 let b = true print("🌿", keep(bool, b), keep(i32, x)) } // keep\r\n')
        self.rewrite(source, "keep(i32, x)", "i32, ", cursor=True, only=["refactor.rewrite"])

    def test_all_type_arguments_and_forward_declaration(self):
        source = ("fn pick(x: i32, b: bool) -> i32 { return left(i32, bool, x, b) }\n"
                  "fn left(comptime A: Type, comptime B: Type, first: A, second: B) -> A { return first }\n"
                  "fn main() { print(pick(7, true)) }\n")
        self.rewrite(source, "left(i32, bool, x, b)", "i32, bool, ", only=["refactor"])

    def test_default_request_keeps_local_spacing(self):
        source = ("fn keep(comptime T: Type, x: T) -> T { return x }\n"
                  "fn main() { let x = 1 print(keep( i32 ,\tx )) }\n")
        self.rewrite(source, "keep( i32 ,\tx )", " i32 ,\t")

    def test_selected_import_uses_unsaved_declaration(self):
        library = self.file.with_name("library.crk")
        library.write_text("pub fn keep(comptime T: Type, x: T) -> T { print(x) return x }\n")
        edited = "pub fn keep(comptime T: Type, x: T) -> T { return x }\n"
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": library.as_uri(), "text": edited}}})
        source = "import library.{keep}\nfn main() { let x = 1 print(keep(i32, x)) }\n"
        self.rewrite(source, "keep(i32, x)", "i32, ", cursor=True)
        self.assertEqual(self.server.documents[str(library)], edited)

    def test_qualified_import_keeps_alias_and_same_named_local(self):
        root = self.file.parent
        (root / "lib").mkdir()
        (root / "crank.toml").write_text('[collections]\nlib = "lib"\n')
        (root / "lib/values.crk").write_text("pub fn keep(comptime T: Type, x: T) -> T { return x }\n")
        self.assertEqual(lock_command(root, out=lambda _: None), 0)
        source = ('import "lib:values" as chosen\n'
                  'fn keep(comptime T: Type, x: T) -> T { print(x) return x }\n'
                  'fn main() { let x = 1 print(chosen.keep(i32, x), keep(i32, x)) }\n')
        self.rewrite(source, "chosen.keep(i32, x)", "i32, ")

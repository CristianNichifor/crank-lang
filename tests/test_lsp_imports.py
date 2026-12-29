"""Automatic imports must be unambiguous and check in the editor overlay."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_imports import auto_import_actions
from crank_lang.tooling.lsp_server import Server


class ImportFixes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main = self.root / "main.crk"
        self.main.touch()
        self.path = str(self.main)
        self.server = Server(io.BytesIO())

    def request(self, text):
        self.server.documents[self.path] = text
        analysis = self.server.analyse(self.path)
        lines = self.server.lines_of(analysis, self.path)
        diagnostics = [self.server._diagnostic(lines, d) for d in analysis.grouped[self.path]]
        self.assertTrue(diagnostics)
        return {"textDocument": {"uri": self.main.as_uri()}, "context": {"diagnostics": diagnostics}}

    def edit(self, text):
        params = self.request(text)
        before = self.server.documents.copy()
        action, = auto_import_actions(self.server, params)
        self.assertEqual(self.server.documents, before)
        self.assertEqual(action["kind"], "quickfix")
        changes = action["edit"]["changes"]
        self.assertEqual(list(changes), [self.main.as_uri()])
        edit, = changes[self.main.as_uri()]
        self.assertEqual(edit["range"]["start"], edit["range"]["end"])
        return edit

    def test_bundled_type_and_value(self):
        self.assertEqual(self.edit("fn f() -> io.Error!void {}")["newText"], 'import "core:io"\n')
        self.assertEqual(self.edit("fn main() { print(mem.Error.OutOfMemory) }")["newText"],
                         'import "base:mem"\n')

    def test_qualified_call_preserves_header_and_item_docs(self):
        source = ('//! File\r\nmodule main\r\n/// Entry\r\n'
                  'fn main() { print("🌲", bytes.starts_with(view("ab"), view("a"))) }\r\n')
        edit = self.edit(source)
        self.assertEqual(edit["newText"], 'import "core:bytes"\r\n')
        self.assertEqual(edit["range"]["start"], {"line": 2, "character": 0})

    def test_checks_unsaved_imported_file_and_private_names(self):
        module = self.root / "scores.crk"
        module.write_text("fn total() -> i32 { return 0 }")
        source = "fn main() { print(scores.total()) }"
        self.assertEqual(auto_import_actions(self.server, self.request(source)), [])
        self.server.documents[str(module)] = "pub fn total() -> i32 { return 1 }"
        self.assertEqual(self.edit(source)["newText"], 'import "project:scores"\n')
        self.assertEqual(self.main.read_text(), "")
        self.assertFalse(module.read_text().startswith("pub"))

    def test_new_unsaved_module_appears_and_disappears_with_its_buffer(self):
        module = self.root / "scores.crk"
        params = self.request("fn main() { print(scores.total()) }")
        self.assertEqual(auto_import_actions(self.server, params), [])
        document = {"uri": module.as_uri(), "version": 1, "text": "pub fn total() -> i32 { return 1 }"}
        self.server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
        action, = auto_import_actions(self.server, params)
        self.assertEqual(action["title"], 'import "project:scores"')
        self.assertFalse(module.exists())
        self.server.handle({"method": "textDocument/didClose", "params": {"textDocument": {"uri": module.as_uri()}}})
        self.assertEqual(auto_import_actions(self.server, params), [])

    def test_new_unsaved_module_makes_bundled_import_ambiguous(self):
        source = 'fn main() { print(bytes.starts_with(view("ab"), view("a"))) }'
        params = self.request(source)
        self.assertEqual(auto_import_actions(self.server, params)[0]["title"], 'import "core:bytes"')
        self.server.documents[str(self.root / "bytes.crk")] = ""
        self.assertEqual(auto_import_actions(self.server, params), [])

    def test_named_roots_and_ambiguity(self):
        (self.root / "other").mkdir()
        (self.root / "crank.toml").write_text('[collections]\nextra = "other"\n')
        body = "pub fn total() -> i32 { return 1 }"
        (self.root / "other" / "scores.crk").write_text(body)
        source = "fn main() { print(scores.total()) }"
        self.assertEqual(auto_import_actions(self.server, self.request(source)), [])
        self.assertFalse((self.root / "crank.lock").exists())
        self.assertEqual(lock_command(self.root, out=lambda _: None), 0)
        self.assertEqual(self.edit(source)["newText"], 'import "extra:scores"\n')
        (self.root / "scores.crk").write_text(body)
        self.assertEqual(auto_import_actions(self.server, self.request(source)), [])

    def test_no_alias_duplicate_or_stale_diagnostic(self):
        source = "fn f() -> io.Error!void {}"
        params = self.request(source)
        self.server.documents[self.path] = "fn main() {}"
        self.assertEqual(auto_import_actions(self.server, params), [])
        self.assertEqual(auto_import_actions(self.server, self.request('import "core:io" as streams\n' + source)), [])
        params = self.request(source)
        params["context"]["diagnostics"][0]["message"] = "stale"
        self.assertEqual(auto_import_actions(self.server, params), [])

    def test_no_implicit_permission_grant(self):
        config = self.root / "crank.toml"
        table = "[permissions]\nproject = []\n"
        config.write_text(table)
        (self.root / "scores.crk").write_text("pub fn show() { print(1) }")
        source = "fn main() { scores.show() }"
        self.assertEqual(auto_import_actions(self.server, self.request(source)), [])
        self.assertEqual(config.read_text(), table)
        config.write_text('[permissions]\nproject = ["output"]\n')
        self.assertEqual(self.edit(source)["newText"], 'import "project:scores"\n')

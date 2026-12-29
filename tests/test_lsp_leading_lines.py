"""Fresh discovery and relocated names on the first imported-file edit."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_index import LeadingLines
from crank_lang.tooling.lsp_server import OverlayLoader, Server


class LeadingLineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.main, self.worker, self.helper = (root / f"{name}.crk" for name in ("main", "worker", "helper"))
        self.config = root / "crank.toml"
        self.config.write_text('[permissions]\nproject = ["output"]\n')
        self.original = 'pub fn value() -> i32 { return 7 }\n'
        self.worker.write_text(self.original)
        self.helper.write_text('pub fn number() -> i32 { return 5 }\n')
        self.main.write_text('import worker.{value}\nimport helper.{number}\nfn main() { print(value() + number()) }\n')
        self.text = "// 🐈 file notice\r\n\r\n" + self.original
        self.server = self.open(self.original)
        self.params = {"textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": 20}}

    def open(self, text, stores=2):
        server = Server(io.BytesIO(), stores=stores)
        for file, content in ((self.main, self.main.read_text()), (self.worker, text)):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": file.as_uri(), "text": content}}})
        return server

    def change(self, text):
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": text}]}})
        return self.server.analyses.unfinished(str(self.main))

    def verify(self, text, methods=("definition", "references")):
        fresh = self.open(text, stores=0)
        self.assertEqual(self.server.published, fresh.published)
        for method in methods:
            query = {"method": "textDocument/" + method, "params": self.params}
            self.assertEqual(self.server.handle(query), fresh.handle(query))

    def test_only_the_edited_entry_checks_and_locations_move(self):
        with patch.object(OverlayLoader, "check", side_effect=AssertionError):
            later = self.change(self.text)
            self.assertIsInstance(later, LeadingLines)
            self.assertNotIn(str(self.main), self.server.stores.held)
            self.assertEqual(self.server.definition(self.params)[0]["range"]["start"]["line"], 2)
        self.verify(self.text)
        self.assertFalse(later.whole)
        self.verify(self.text, ("hover",))
        self.assertTrue(later.whole)

    def test_rediscovery_omits_only_unchanged_function_bodies(self):
        discover = OverlayLoader.discover
        bodies = {}

        def record(loader, path):
            program = discover(loader, path)
            for node in program.children:
                if node.kind == "fn":
                    bodies[node.token.file] = bool(node.children)
            return program

        with patch.object(OverlayLoader, "discover", record):
            self.assertIsInstance(self.change(self.text), LeadingLines)
        self.assertFalse(bodies[str(self.main)])
        self.assertFalse(bodies[str(self.helper)])
        self.assertTrue(bodies[str(self.worker)])
        # A later full query must still receive the original complete trees.
        for path in (self.main, self.helper):
            program = self.server.parse_cache.parse(path, path.read_text())
            self.assertTrue(next(node for node in program.children if node.kind == "fn").children)
        self.verify(self.text, ("definition", "references", "hover"))

    def test_new_target_file_invalidates_rediscovery(self):
        self.helper.with_suffix(".native.crk").write_text(self.helper.read_text())
        self.assertNotIsInstance(self.change(self.text), LeadingLines)
        self.verify(self.text, ())
        self.assertTrue(any(items for group in self.server.published.values() for items in group.values()))

    def test_a_second_edit_with_a_type_error_and_repair(self):
        self.assertIsInstance(self.change(self.text), LeadingLines)
        wrong = self.text.replace("i32 { return 7", "bool { return true")
        self.assertNotIsInstance(self.change(wrong), LeadingLines)
        self.verify(wrong, ())
        self.assertTrue(any(items for group in self.server.published.values() for items in group.values()))
        self.change(self.original)
        self.verify(self.original)

    def test_new_import_on_disk_requires_discovery_and_fresh_checks(self):
        self.helper.write_text('import absent.{value}\npub fn number() -> i32 { return value() }\n')
        self.assertNotIsInstance(self.change(self.text), LeadingLines)
        self.verify(self.text, ())
        self.assertTrue(any(items for group in self.server.published.values() for items in group.values()))

    def test_reference_spans_are_current_after_a_second_leading_edit(self):
        self.assertIsInstance(self.change(self.text), LeadingLines)
        second = "// another line\n" + self.text
        self.assertNotIsInstance(self.change(second), LeadingLines)
        self.verify(second)
        self.assertEqual(self.server.definition(self.params)[0]["range"]["start"]["line"], 3)

    def test_rename_checks_current_tokens_and_returns_fresh_edits(self):
        later = self.change(self.text)
        self.assertIsInstance(later, LeadingLines)
        fresh = self.open(self.text, stores=0)
        query = {"method": "textDocument/rename", "params": {**self.params, "newName": "answer"}}
        expected = fresh.handle(query)
        self.assertIn(self.worker.as_uri(), expected["changes"])
        self.assertEqual(self.server.handle(query), expected)
        self.assertTrue(later.whole)

    def test_other_disk_changes_and_doc_comments_do_not_reuse_the_index(self):
        for kind in ("manifest", "dependency", "doc", "code", "lex"):
            with self.subTest(kind=kind):
                self.config.write_text('[permissions]\nproject = ["output"]\n')
                self.helper.write_text('pub fn number() -> i32 { return 5 }\n')
                self.server = self.open(self.original)
                text = self.text
                if kind == "manifest": self.config.write_text('[permissions]\nproject = []\n')
                if kind == "dependency": self.helper.write_text('pub fn number() -> bool { return true }\n')
                if kind == "doc": text = "/// notice\n" + self.original
                if kind == "code": text = "fn extra() {}\n" + self.original
                if kind == "lex": text = "\x00\n" + self.original
                self.assertNotIsInstance(self.change(text), LeadingLines)
                self.verify(text, ())

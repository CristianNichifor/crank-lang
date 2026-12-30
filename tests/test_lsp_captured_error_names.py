"""First navigation can use error helper names from the store's original parse."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_store
from crank_lang.tooling.lsp_index import OpeningStore
from crank_lang.tooling.lsp_server import Server


class CapturedErrorNames(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / "crank.toml").write_text("")
        self.main = root / "main.crk"
        self.worker = root / "worker.crk"
        self.checks = root / "checks.crk"
        self.worker.write_text('pub error Error { Bad = "bad" }\npub fn value() -> i32 { return 7 }\n')
        self.main.write_text('import "core:option"\nimport "project:worker"\n'
                             'fn main() { print(worker.value(), error_message(worker.Error.Bad)) }\n')
        self.checks.write_text('import "core:option"\nimport "project:worker"\n'
                               'fn show() { print(worker.value(), error_name(worker.Error.Bad)) }\n')
        self.params = {"textDocument": {"uri": self.main.as_uri()},
                       "position": {"line": 2, "character": 26}}

    def open(self, limit):
        server = Server(io.BytesIO(), stores=limit)
        for path in (self.main, self.worker):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": path.read_text()}}})
        return server

    def test_one_parse_for_entry_and_closed_importer_across_open_and_navigation(self):
        fresh = self.open(0)
        expected = fresh.references(self.params)
        self.assertEqual(len(expected), 3)
        with patch.object(module_store, "_parse_module", wraps=module_store._parse_module) as parse:
            server = self.open(2)
            self.assertEqual(server.references(self.params), expected)
            self.assertEqual(server.definition(self.params), fresh.definition(self.params))
        store = server.stores.held[str(self.main)][0]
        self.assertIsInstance(store, OpeningStore)
        self.assertEqual(store.index.texts, {"error_message"})
        closed = server.reference_stores.held[str(self.checks)][0]
        self.assertEqual(closed.index.texts, {"error_name"})
        paths = [call.args[0] for call in parse.call_args_list]
        self.assertEqual((paths.count(self.main), paths.count(self.checks)), (1, 1))

    def test_sibling_borrows_a_shared_modules_summary_by_digest(self):
        helper = self.main.with_name("helper.crk")
        helper.write_text('pub error Error { Bad = "bad" }\n'
                          'pub fn show() { print(error_message(Error.Bad)) }\n')
        self.worker.write_text('import "project:helper"\n' + self.worker.read_text())
        expected = self.open(0).references(self.params)
        with patch.object(module_store, "_parse_module", wraps=module_store._parse_module) as parse:
            server = self.open(2)
            self.assertEqual(server.references(self.params), expected)
        closed = server.reference_stores.held[str(self.checks)][0]
        self.assertEqual(closed.index.texts, {"error_name", "error_message"})
        self.assertEqual([call.args[0] for call in parse.call_args_list].count(helper), 1)

    def test_new_spelling_comments_and_removed_inputs_drop_old_answers(self):
        server = self.open(2)
        original = self.checks.read_text()
        server.references(self.params)
        closed = server.reference_stores.held[str(self.checks)][0]
        for source, names in (
                (original.replace("error_name", "error_message"), {"error_message"}),
                (original.replace("error_name(worker.Error.Bad)", '"error_name"') + "// error_message\n", set()),
                (original.replace("error_name(worker.Error.Bad)", '"plain"'), set()),
                (original, {"error_name"})):
            with self.subTest(source=source):
                self.checks.write_text(source)
                self.assertEqual(server.references(self.params), self.open(0).references(self.params))
                self.assertIs(server.reference_stores.held[str(self.checks)][0], closed)
                self.assertEqual(closed.index.texts, names)
                self.assertLessEqual(set(closed.index.naming), set(closed.texts.values()))
                for path, (digest, _) in closed.parsed_helpers.items():
                    self.assertEqual(closed.texts[path], digest)

    def test_dependency_can_change_on_disk_before_its_first_workspace_check(self):
        helper = self.main.with_name("helper.crk")
        source = ('pub error Error { Bad = "bad" }\n'
                  'pub fn show() { print(error_message(Error.Bad)) }\n')
        helper.write_text(source)
        self.worker.write_text('import "project:helper"\n' + self.worker.read_text())
        server = self.open(2)
        helper.write_text(source.replace("error_message", "error_name"))
        self.assertEqual(server.references(self.params), self.open(0).references(self.params))
        closed = server.reference_stores.held[str(self.checks)][0]
        self.assertEqual(closed.index.texts, {"error_name"})
        self.assertEqual(closed.index.naming[closed.texts[helper]], {"error_name"})

    def test_select_only_present_words_and_reject_shadowed_declarations(self):
        from crank_lang.frontend import error_handlers
        from crank_lang.tooling.lsp_index import IndexStore
        from crank_lang.tooling.lsp_store import NeedsWhole

        buffers = {str(self.main): self.main.read_text()}
        store = OpeningStore(self.main, buffers)
        store.sources, store.texts, store.digests, store.capture_sources = {}, {}, {}, {}
        store._text(self.main)
        with patch.object(error_handlers, "_values_found", wraps=error_handlers._values_found) as walk:
            store._parse(self.main)
        self.assertEqual(walk.call_args.args[2], {"error_message"})
        self.assertEqual(IndexStore()._texts(store, None), {"error_message"})

        buffers[str(self.main)] = "fn error_message() {}\n"
        store._text(self.main)
        store._parse(self.main)
        with self.assertRaises(NeedsWhole):
            IndexStore()._texts(store, None)

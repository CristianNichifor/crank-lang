"""One direct importer can supply locations from the initial cross-document query."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_index import IndexStore
from crank_lang.tooling.lsp_server import Server
from crank_lang.tooling.lsp_store import NeedsWhole


class EagerImporterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.worker = self.root / "worker.crk"
        self.worker.write_text("module worker\npub fn value() -> i32 { return 7 }\n")
        self.main = self.root / "main.crk"
        self.main.write_text('import "project:worker"\nfn main() { print(worker.value()) }\n')
        self.extra = self.root / "extra.crk"
        self.extra.write_text('import "project:worker" as data\nfn extra() -> i32 { return data.value() }\n')
        self.server = self.open()

    def open(self, *, stores=1, dependency=True):
        server = Server(io.BytesIO(), stores=stores)
        server.initialize({"rootUri": self.root.as_uri()})
        for path in (self.main, self.worker) if dependency else (self.main,):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": path.read_text()}}})
        return server

    def params(self, path):
        return {"textDocument": {"uri": path.as_uri()},
                "position": {"line": 1, "character": path.read_text().splitlines()[1].index("value")}}

    def test_initial_query_claims_one_slot_and_leaves_other_importers_ordinary(self):
        other = self.root / "other.crk"
        other.write_text(self.extra.read_text())
        params = self.params(self.main)
        expected = self.open(stores=0).references(params)
        self.assertEqual(len(expected), 4)
        with patch.object(self.server, "_importer_references", wraps=self.server._importer_references) as checked:
            self.assertEqual(self.server.references(params), expected)
            checked.assert_called_once_with(str(self.extra))
        self.assertEqual(set(self.server.reference_stores.held), {str(self.extra)})
        self.assertEqual(set(self.server.scanned), {str(other)})
        self.assertEqual(set(self.server.published), {str(self.main), str(self.worker)})

    def test_same_document_closed_provider_and_highlights_do_not_start_a_store(self):
        for server, path in ((self.server, self.worker), (self.open(dependency=False), self.main),
                             (self.open(stores=0), self.main)):
            self.assertEqual(len(server.references(self.params(path))), 3)
            self.assertFalse(server.reference_stores.held)
            self.assertIn(str(self.extra), server.scanned)
        other = self.open()
        self.assertTrue(other.highlights(self.params(self.main)))
        self.assertFalse(other.reference_stores.held)
        self.assertFalse(other.scanned)

    def test_same_spelling_from_another_root_cannot_take_the_slot(self):
        # Without a manifest, each entry has its own project directory.
        folder = self.root / "nested"
        folder.mkdir()
        (folder / "worker.crk").write_text(self.worker.read_text())
        nested = folder / "client.crk"
        nested.write_text(self.extra.read_text())
        self.extra.unlink()
        with patch.object(self.server, "_importer_references", side_effect=AssertionError):
            sites = self.server.references(self.params(self.main))
        self.assertEqual({site["uri"] for site in sites}, {self.main.as_uri(), self.worker.as_uri()})
        self.assertIn(str(nested), self.server.scanned)

    def test_hint_never_substitutes_for_the_importer_check(self):
        self.extra.write_text("fn value() -> i32 { return 11 }\n")
        with patch.object(self.server, "_direct_import", return_value=True):
            sites = self.server.references(self.params(self.main))
        self.assertEqual(len(sites), 2)
        self.assertFalse(self.server.reference_stores.held)

    def test_unavailable_module_index_returns_whole_results_once(self):
        params = self.params(self.main)
        expected = self.open(stores=0).references(params)
        with patch.object(IndexStore, "index", side_effect=NeedsWhole) as index:
            self.assertEqual(self.server.references(params), expected)
            self.assertEqual(self.server.references(params), expected)
        index.assert_called_once()
        self.assertFalse(self.server.reference_stores.held)
        self.assertIn(str(self.extra), self.server.scanned)

    def test_rename_after_capture_uses_whole_importer(self):
        params = {**self.params(self.main), "newName": "answer"}
        expected = self.open(stores=0).rename(params)
        self.server.references(params)
        self.assertIn(str(self.extra), self.server.reference_stores.held)
        with patch.object(self.server, "_importer_references", side_effect=AssertionError):
            self.assertEqual(self.server.rename(params), expected)
        self.assertIn(self.extra.as_uri(), expected["changes"])
        self.assertTrue(self.server.scanned[str(self.extra)].loaded)

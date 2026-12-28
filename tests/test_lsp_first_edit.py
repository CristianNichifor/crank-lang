"""Only the last navigated importer collects spans on a cold edit."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_index import FirstEditStore, IndexStore
from crank_lang.tooling.lsp_server import Server
from crank_lang.tooling.lsp_store import NeedsWhole, Superseded


class FirstEditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.worker = self.root / "worker.crk"
        self.worker.write_text("pub fn value() -> i32 { return 7 }\n")
        self.main = self.root / "main.crk"
        self.other = self.root / "other.crk"
        for path in (self.main, self.other):
            path.write_text("import worker.{value}\nfn main() { print(value()) }\n")
        self.server = Server(io.BytesIO())
        for path in (self.main, self.other, self.worker):
            self.open(self.server, path)

    def open(self, server, path):
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": path.as_uri(), "text": path.read_text()}}})

    def sites(self, path, method="references", *, server=None):
        return (server or self.server).handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": path.as_uri()}, "position": {"line": 1, "character": 20}}})

    def compare_fresh(self, path):
        fresh = Server(io.BytesIO(), stores=0)
        fresh.documents.update(self.server.documents)
        for file in fresh.documents:
            fresh.analyse(file)
        for method in ("definition", "references"):
            expected = self.sites(path, method, server=fresh)
            self.assertTrue(expected)
            self.assertEqual(self.sites(path, method), expected)

    def edit(self, text):
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": text}]}})

    def store(self, path):
        return self.server.stores.held[str(path)][0]

    def test_only_one_importer_captures_once_and_index_consumes_the_capture(self):
        self.sites(self.other)
        self.sites(self.main)
        self.edit("\n" + self.worker.read_text())
        cold = self.store(self.main)
        self.assertIsInstance(cold, FirstEditStore)
        self.assertIn(self.worker, cold.captured)
        self.assertIn(self.main, cold.captured)
        self.assertIsNone(self.store(self.worker).captured)
        self.assertIsNone(self.store(self.other).captured)
        with patch.object(IndexStore, "_recheck", side_effect=AssertionError) as repeated:
            definition, = self.sites(self.main, "definition")
            self.assertEqual(definition["range"]["start"]["line"], 1)
            repeated.assert_not_called()
        self.assertFalse(cold.captured)
        self.assertFalse(self.server.analyses.unfinished(str(self.main)).whole)
        self.compare_fresh(self.main)
        self.edit("\n\n" + self.worker.read_text())
        self.assertIs(cold, self.store(self.main))
        self.assertFalse(cold.captured)
        self.compare_fresh(self.main)

    def test_without_import_navigation_all_entries_stay_lazy(self):
        self.sites(self.main, "documentHighlight")
        self.edit("\n" + self.worker.read_text())
        for entry in (self.main, self.other, self.worker):
            self.assertIsNone(self.store(entry).captured)
        self.compare_fresh(self.main)

    def test_different_refresh_discards_unclaimed_spans(self):
        self.sites(self.main)
        self.edit("\n" + self.worker.read_text())
        cold = self.store(self.main)
        self.assertTrue(cold.captured)
        unrelated = self.root / "another.crk"
        unrelated.write_text("fn another() {}\n")
        self.open(self.server, unrelated)
        self.assertFalse(cold.captured)
        self.compare_fresh(self.main)

    def test_interrupted_index_clears_the_capture_and_retries(self):
        self.sites(self.main)
        self.edit("\n" + self.worker.read_text())
        with patch.object(IndexStore, "index", side_effect=Superseded), self.assertRaises(Superseded):
            self.sites(self.main, "definition")
        self.assertFalse(self.store(self.main).captured)
        self.compare_fresh(self.main)

    def test_ordinary_fallback_preserves_locations_and_drops_spans(self):
        self.sites(self.main)
        self.edit("\n" + self.worker.read_text())
        with patch.object(IndexStore, "index", side_effect=NeedsWhole):
            self.compare_fresh(self.main)
        self.assertFalse(self.store(self.main).captured)
        self.assertTrue(self.server.analyses.unfinished(str(self.main)).whole)

    def test_changed_signature_reports_errors_and_repairs_without_stale_spans(self):
        self.sites(self.main)
        self.edit("pub fn value(n: i32) -> i32 { return n }\n")
        for path in (self.main, self.other):
            analysis = self.server.analyses.unfinished(str(path))
            self.assertTrue(analysis.grouped[str(path)])
            self.assertFalse(self.store(path).captured)
        self.edit("\n" + self.worker.read_text())
        self.compare_fresh(self.main)

    def test_existing_error_helpers_avoid_a_second_importer_check_and_tree_copy(self):
        # The source text for the helper is already available in the parser
        # cache. Its name must survive checking and lowering of the copy.
        self.main.write_text(self.main.read_text()
                             + 'type Pair(comptime T: Type) { value: T }\n'
                             + 'error Error { Empty = "nothing here" }\n'
                             + 'fn show() { print(error_message(Error.Empty)) }\n')
        self.open(self.server, self.main)
        self.sites(self.main)
        self.edit("\n" + self.worker.read_text())
        cold = self.store(self.main)
        self.assertIn(self.main, cold.captured)
        with (patch.object(IndexStore, "_recheck", side_effect=AssertionError) as repeated,
              patch.object(cold.parse_cache, "_restore", side_effect=AssertionError) as copied):
            definition, = self.sites(self.main, "definition")
            self.assertEqual(definition["range"]["start"]["line"], 1)
            repeated.assert_not_called()
            copied.assert_not_called()
        self.assertFalse(self.server.analyses.unfinished(str(self.main)).whole)
        self.assertEqual(cold.index.texts, {"error_message"})
        self.compare_fresh(self.main)

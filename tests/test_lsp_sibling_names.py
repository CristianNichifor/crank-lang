"""A smaller importer can omit a sibling's project-only modules."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_index import OpeningStore, SiblingReferenceStore
from crank_lang.tooling.lsp_server import Server


class SiblingNames(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
        self.main = root / "main.crk"
        self.worker = root / "worker.crk"
        self.helper = root / "helper.crk"
        self.extra = root / "extra.crk"
        self.checks = root / "checks.crk"
        self.main.write_text('import "core:option"\nimport "project:extra"\nimport "project:worker"\n'
                             'fn main() { print(worker.value() + extra.amount()) }\n')
        self.worker.write_text('import "project:helper"\npub fn value() -> i32 { return helper.number() }\n')
        self.helper.write_text('pub fn number() -> i32 { return 7 }\n')
        self.extra.write_text('pub fn amount() -> i32 { return 11 }\n')
        self.checks.write_text('import "project:worker"\nfn check_value() -> i32 { return worker.value() }\n')
        self.params = {"textDocument": {"uri": self.main.as_uri()},
                       "position": {"line": 3, "character": 26}}

    def open(self, limit):
        server = Server(io.BytesIO(), stores=limit)
        for path in (self.main, self.worker):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": path.read_text()}}})
        return server

    def test_sibling_only_module_does_not_invalidate_shared_dependencies(self):
        server = self.open(2)
        self.assertIsInstance(server.stores.held[str(self.main)][0], OpeningStore)
        sites = server.references(self.params)
        self.assertEqual(len(sites), 3)
        self.assertEqual(sites, self.open(0).references(self.params))
        closed = server.reference_stores.held[str(self.checks)][0]
        self.assertIsInstance(closed, SiblingReferenceStore)
        self.assertEqual(closed.rechecked, [str(self.checks)])
        self.assertNotIn(self.extra, closed.modules)
        donor = server.stores.held[str(self.main)][0]
        self.assertIn(self.extra, donor.modules)
        for file in (self.helper, self.worker):
            self.assertIsNot(closed.modules[file], donor.modules[file])
            self.assertIs(closed.index.sound[str(file)].part, donor.index.sound[str(file)].part)

    def test_reached_dependency_under_a_different_name_still_invalidates(self):
        self.checks.write_text("import worker.{value}\nfn check_value() -> i32 { return value() }\n")
        server = self.open(2)
        self.assertEqual(server.references(self.params), self.open(0).references(self.params))
        closed = server.reference_stores.held[str(self.checks)][0]
        self.assertIn(str(self.worker), closed.rechecked)

    def test_changed_disk_input_is_checked_before_borrowing(self):
        server = self.open(2)
        self.helper.write_text("// moved\n" + self.helper.read_text())
        self.assertEqual(server.references(self.params), self.open(0).references(self.params))
        closed = server.reference_stores.held[str(self.checks)][0]
        self.assertIn(str(self.helper), closed.rechecked)
        self.assertEqual(closed.sources[self.helper], self.helper.read_text())

    def test_edit_and_undo_use_current_locations(self):
        server = self.open(2)
        original = self.worker.read_text()
        server.references(self.params)
        closed = server.reference_stores.held[str(self.checks)][0]
        for source in ("// moved\r\n" + original, original):
            fresh = self.open(0)
            for instance in (server, fresh):
                instance.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": source}]}})
            self.assertEqual(server.references(self.params), fresh.references(self.params))
            self.assertEqual(server.definition(self.params), fresh.definition(self.params))
            self.assertEqual(server.published, fresh.published)
            self.assertIs(server.reference_stores.held[str(self.checks)][0], closed)

    def test_interrupted_discovery_cannot_keep_unvalidated_slots_for_repair(self):
        server = self.open(2)
        donor = server.stores.held[str(self.main)][0]
        self.checks.write_text("fn broken(\n")
        closed = SiblingReferenceStore(self.checks, server.documents, sibling=donor)
        self.assertTrue(closed.check_resident().diagnostics)
        self.assertFalse(closed.modules)
        self.checks.write_text("import worker.{value}\nfn check_value() -> i32 { return value() }\n")
        self.assertFalse(closed.check_resident().diagnostics)
        self.assertIn(str(self.worker), closed.rechecked)

"""A first edit may reuse checked dependencies of a sibling importer."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


class SiblingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main = self.root / "main.crk"
        self.worker = self.root / "worker.crk"
        self.checks = self.root / "checks.crk"
        self.helper = self.root / "helper.crk"
        self.config = self.root / "crank.toml"
        self.config.write_text('[permissions]\nproject = ["output"]\n')
        self.helper.write_text('pub fn number() -> i32 { return 7 }\n')
        self.worker.write_text('import "project:helper"\npub fn value() -> i32 { return helper.number() }\n')
        self.main.write_text('import "project:worker"\nfn main() { print(worker.value()) }\n')
        self.checks.write_text('import "project:worker"\nfn extra() -> i32 { return worker.value() }\n')
        self.params = {"textDocument": {"uri": self.main.as_uri()},
                       "position": {"line": 1, "character": 26}}
        self.server = self.open(2, self.worker.read_text())
        self.assertEqual(len(self.server.references(self.params)), 3)
        self.sibling = self.server.reference_stores.held[str(self.checks)][0]

    def open(self, limit, text):
        server = Server(io.BytesIO(), stores=limit)
        for path, source in ((self.main, self.main.read_text()), (self.worker, text)):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": source}}})
        return server

    def change(self, text):
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": text}]}})

    def verify(self, text, *, error=False):
        fresh = self.open(0, text)
        self.assertEqual(self.server.published, fresh.published)
        self.assertEqual(any(items for group in fresh.published.values() for items in group.values()), error)
        for method in ("definition", "references"):
            request = {"method": "textDocument/" + method, "params": self.params}
            self.assertEqual(self.server.handle(request), fresh.handle(request))

    def test_initial_dependency_checks_are_private_and_reused(self):
        text = "\n" + self.worker.read_text()
        self.change(text)
        cold = self.server.stores.held[str(self.main)][0]
        self.assertNotIn(str(self.helper), cold.rechecked)
        self.assertIn(str(self.worker), cold.rechecked)
        self.assertIn(str(self.main), cold.rechecked)
        self.assertNotIn(self.checks, cold.numbers)
        self.assertNotIn(self.main, self.sibling.numbers)
        helper = cold.modules[self.helper]
        self.assertIsNot(helper, self.sibling.modules[self.helper])
        self.assertIsNot(helper.used, self.sibling.modules[self.helper].used)
        self.assertIs(cold.index.sound[str(self.helper)].module, helper)
        self.assertEqual(self.sibling.turn, 1)
        self.verify(text)

    def test_edited_entry_checks_only_itself_and_keeps_private_dependency_cursors(self):
        text = "\n" + self.worker.read_text()
        self.change(text)
        edited = self.server.stores.held[str(self.worker)][0]
        self.assertEqual(edited.rechecked, [str(self.worker)])
        self.assertEqual(edited.files[0], self.worker)
        self.assertEqual(self.sibling.files[0], self.checks)
        self.assertEqual(edited.numbers[self.helper], self.sibling.numbers[self.helper])
        self.assertNotIn(self.checks, edited.modules)
        self.assertIsNone(edited.captured)
        self.assertIsNot(edited.modules[self.helper], self.sibling.modules[self.helper])
        self.assertIsNot(edited.modules[self.helper].placed, self.sibling.modules[self.helper].placed)
        self.assertIs(edited.index.sound[str(self.helper)].module, edited.modules[self.helper])
        self.assertEqual(len(self.server.reference_stores.held), 1)
        self.verify(text)

    def test_edited_entry_rechecks_a_dependency_imported_under_another_name(self):
        text = "import helper.{number}\npub fn value() -> i32 { return number() }\n"
        self.change(text)
        edited = self.server.stores.held[str(self.worker)][0]
        self.assertIn(str(self.helper), edited.rechecked)
        self.verify(text)

    def test_edited_entry_can_import_the_previous_root_after_removing_the_old_edge(self):
        self.checks.write_text("pub fn other() -> i32 { return 9 }\n")
        text = 'import "project:checks"\npub fn value() -> i32 { return checks.other() }\n'
        self.change(text)
        edited = self.server.stores.held[str(self.worker)][0]
        self.assertIn(str(self.checks), edited.rechecked)
        self.assertNotIn(self.helper, edited.modules)
        self.verify(text)

    def test_unannounced_disk_change_is_observed_and_repaired(self):
        original = self.helper.read_text()
        self.helper.write_text("pub fn number() -> bool { return true }\n")
        text = "\n" + self.worker.read_text()
        self.change(text)
        self.verify(text, error=True)
        self.helper.write_text(original)
        self.change("\n" + text)
        self.verify("\n" + text)

    def test_changed_permissions_are_rechecked(self):
        self.config.write_text("[permissions]\nproject = []\n")
        text = "\n" + self.worker.read_text()
        self.change(text)
        self.verify(text, error=True)

    def test_missing_dependency_identity_falls_back_to_cold(self):
        text = "\n" + self.worker.read_text()
        self.sibling.modules[self.worker].used[self.helper] = object()
        self.change(text)
        cold = self.server.stores.held[str(self.main)][0]
        self.assertIn(str(self.helper), cold.rechecked)
        self.verify(text)

    def test_edit_before_navigation_checks_the_shared_dependency_once(self):
        self.server = self.open(2, self.worker.read_text())
        text = "\n" + self.worker.read_text()
        self.change(text)
        edited = self.server.stores.held[str(self.worker)][0]
        importer = self.server.stores.held[str(self.main)][0]
        self.assertIn(str(self.helper), edited.rechecked)
        self.assertNotIn(str(self.helper), importer.rechecked)
        self.assertIn(str(self.worker), importer.rechecked)
        self.assertIsNot(edited.modules[self.helper], importer.modules[self.helper])
        self.assertIsNone(importer.captured)
        self.assertFalse(self.server.reference_stores.held)
        self.verify(text)

    def test_first_references_after_an_edit_reuse_the_open_importer(self):
        self.server = self.open(2, self.worker.read_text())
        text = "\n" + self.worker.read_text()
        self.change(text)
        self.verify(text)
        importer = self.server.stores.held[str(self.main)][0]
        self.assertEqual(list(self.server.reference_stores.held), [str(self.checks)])
        closed = self.server.reference_stores.held[str(self.checks)][0]
        self.assertEqual(closed.rechecked, [str(self.checks)])
        for shared in (self.worker, self.helper):
            self.assertIsNot(closed.modules[shared], importer.modules[shared])
            self.assertIs(closed.held[shared], importer.held[shared])
            self.assertIsNot(closed.index.sound[str(shared)], importer.index.sound[str(shared)])
        self.assertFalse(closed.captured)

    def test_first_references_after_leading_lines_borrow_from_the_edited_module(self):
        # The main graph is larger than worker's, so the first edit
        # relocates its open index without building a main module store.
        extra = self.root / "extra.crk"
        extra.write_text("pub fn amount() -> i32 { return 1 }\n")
        self.main.write_text('import "project:worker"\nimport "project:extra"\n'
                             'fn main() { print(worker.value() + extra.amount()) }\n')
        self.params["position"]["line"] = 2
        text = "// notice\r\n" + self.worker.read_text()
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.server = self.open(2, self.worker.read_text())
                self.change(text)
                self.assertNotIn(str(self.main), self.server.stores.held)
                edited = self.server.stores.held[str(self.worker)][0]
                if changed:
                    self.helper.write_text(self.helper.read_text().replace("7", "8"))
                self.verify(text)
                self.assertEqual(list(self.server.reference_stores.held), [str(self.checks)])
                closed = self.server.reference_stores.held[str(self.checks)][0]
                self.assertIn(str(self.worker), closed.rechecked)
                self.assertIn(str(self.checks), closed.rechecked)
                self.assertEqual(str(self.helper) in closed.rechecked, changed)
                self.assertEqual(closed.sources[self.helper], self.helper.read_text())
                self.assertIsNot(closed.modules[self.helper], edited.modules[self.helper])
                if not changed:
                    self.assertIs(closed.held[self.helper], edited.held[self.helper])

    def test_navigation_adapter_counts_only_the_new_importer(self):
        from tools.bench.profile_lsp_navigation import NavigationServer
        self.server = NavigationServer(self.root)
        for path in (self.main, self.worker):
            self.server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": path.read_text()}}})
        self.change("\n" + self.worker.read_text())
        first = self.server.references(self.params)
        self.assertEqual(len(first), 3)
        self.assertEqual(self.server.rechecked, 1)
        self.assertEqual(self.server.module_reused, 0)
        self.assertEqual(self.server.references(self.params), first)
        self.assertEqual(self.server.rechecked, 1)
        self.assertEqual(self.server.module_reused, 1)

    def test_first_references_after_an_edit_detect_a_changed_dependency(self):
        self.server = self.open(2, self.worker.read_text())
        text = "\n" + self.worker.read_text()
        self.change(text)
        self.helper.write_text(self.helper.read_text().replace("7", "8"))
        self.verify(text)
        closed = self.server.reference_stores.held[str(self.checks)][0]
        self.assertIn(str(self.helper), closed.rechecked)
        self.assertEqual(closed.sources[self.helper], self.helper.read_text())
        # Only the disk change and new importer need fresh bodies. A second
        # scan can reuse the complete, separately validated importer.
        self.assertEqual(closed.rechecked, [str(self.helper), str(self.checks)])
        self.verify(text)
        self.assertIs(self.server.reference_stores.held[str(self.checks)][0], closed)
        self.assertEqual(closed.rechecked, [])

    def test_only_one_cold_importer_borrows_without_navigation(self):
        self.server = self.open(3, self.worker.read_text())
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": self.checks.as_uri(), "text": self.checks.read_text()}}})
        self.change("\n" + self.worker.read_text())
        stores = [self.server.stores.held[str(path)][0] for path in (self.main, self.checks)]
        self.assertEqual(sum(str(self.helper) not in store.rechecked for store in stores), 1)
        self.assertTrue(all(store.captured is None for store in stores))

    def test_without_a_closed_importer_the_edited_entry_supplies_dependencies(self):
        self.checks.unlink()
        self.server = self.open(2, self.worker.read_text())
        self.assertEqual(len(self.server.references(self.params)), 2)
        self.assertFalse(self.server.reference_stores.held)
        text = "\n" + self.worker.read_text()
        self.change(text)
        cold = self.server.stores.held[str(self.main)][0]
        self.assertNotIn(str(self.helper), cold.rechecked)
        self.assertIn(str(self.worker), cold.rechecked)
        self.verify(text)

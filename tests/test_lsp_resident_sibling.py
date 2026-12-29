"""Semantic edits before navigation in a project with an already edited importer."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_index import IndexStore
from crank_lang.tooling.lsp_server import Server


class ResidentSiblingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = root = Path(directory.name).resolve()
        (root / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
        self.main, self.worker, self.helper, self.extra, self.other = (
            root / f"{stem}.crk" for stem in ("main", "worker", "helper", "extra", "other"))
        self.helper.write_text("pub fn amount() -> i32 { return 7 }\n")
        self.extra.write_text("pub fn add() -> i32 { return 11 }\n")
        self.worker.write_text("import helper.{amount}\npub fn value() -> i32 { return amount() }\n")
        imports = "import worker.{value}\nimport extra.{add}\n"
        self.main.write_text(imports + "fn main() { print(value() + add()) }\n")
        self.other.write_text(imports + "fn other() -> i32 { return value() + add() }\n")
        self.server = Server(io.BytesIO(), stores=3)
        self.open(self.server, self.main, self.main.read_text())
        self.change(self.main, self.main.read_text().replace("+", "-"))
        self.open(self.server, self.worker, self.worker.read_text())
        self.open(self.server, self.other, self.other.read_text())
        self.assertEqual(list(self.server.stores.held), [str(self.main)])
        self.assertFalse(self.server.reference_stores.held)

    def store(self, path):
        return self.server.stores.held[str(path)][0]

    def open(self, server, path, text):
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": path.as_uri(), "text": text}}})

    def change(self, path, text):
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": path.as_uri()}, "contentChanges": [{"text": text}]}})

    def compare_fresh(self, *, error=False):
        fresh = Server(io.BytesIO(), stores=0)
        for file, text in self.server.documents.items():
            self.open(fresh, Path(file), text)
        self.assertEqual(self.server.published, fresh.published)
        self.assertEqual(any(items for group in fresh.published.values() for items in group.values()), error)
        for path in (self.main, self.other):
            line = self.server.documents[str(path)].splitlines()[2]
            params = {"textDocument": {"uri": path.as_uri()},
                      "position": {"line": 2, "character": line.index("value") + 1}}
            for method in ("definition", "references"):
                request = {"method": "textDocument/" + method, "params": params}
                expected = fresh.handle(request)
                if not error:
                    self.assertTrue(expected)
                self.assertEqual(self.server.handle(request), expected)

    def test_importers_share_the_changed_module_and_their_other_dependencies(self):
        changed = self.worker.read_text().replace("return amount()", "return amount() * 2")
        self.change(self.worker, changed)
        main, worker, other = (self.store(file) for file in (self.main, self.worker, self.other))
        self.assertEqual(worker.rechecked, [str(self.worker)])
        self.assertIn(str(self.worker), main.rechecked)
        self.assertEqual(other.rechecked, [str(self.other)])
        for file in (self.worker, self.helper, self.extra):
            self.assertIs(other.held[file], main.held[file])
            self.assertIsNot(other.modules[file], main.modules[file])
        self.assertEqual(len(self.server.stores.held), 3)
        self.assertFalse(self.server.reference_stores.held)
        self.compare_fresh()
        self.change(self.worker, "pub fn value() -> bool { return false }\n")
        self.compare_fresh(error=True)
        self.change(self.worker, changed)
        self.compare_fresh()

    def test_after_references_without_a_closed_importer_reuse_the_open_index(self):
        # Only the importing program needs error_message. This changes
        # generated declarations for error enums, never the plain helper.
        self.extra.write_text(self.extra.read_text() + 'pub error Failure { Missing = "missing" }\n')
        self.open(self.server, self.helper, "import extra.{add}\npub fn amount() -> i32 { return add() }\n")
        self.change(self.main, self.main.read_text() + 'type Pair(comptime T: Type) { value: T }\n'
                    'error Error { Empty = "empty" }\nfn show() { print(error_message(Error.Empty)) }\n')
        self.compare_fresh()
        self.assertEqual(self.store(self.main).index.texts, {"error_message"})
        self.assertEqual(self.server.navigated_import, (str(self.other), str(self.worker)))
        self.assertFalse(self.server.reference_stores.held)
        checked, original = [], IndexStore._recheck

        def record(index, store, path, *args):
            checked.append((store.entry, path))
            return original(index, store, path, *args)

        with patch.object(IndexStore, "_recheck", record):
            self.change(self.worker, self.worker.read_text().replace("amount()", "amount() * 2"))
            self.assertEqual(self.store(self.worker).rechecked, [str(self.worker)])
            self.compare_fresh()
        self.assertIn((self.worker, self.worker), checked)
        self.assertIn((self.worker, self.extra), checked)
        self.assertNotIn((self.worker, self.helper), checked)

    def test_unannounced_disk_changes_reach_both_importers(self):
        self.helper.write_text("pub fn amount() -> i32 { return 123 }\n")
        self.extra.write_text("pub fn add() -> i32 { return 456 }\n")
        self.change(self.worker, self.worker.read_text().replace("amount() }", "amount() + 1 }"))
        self.assertIn(str(self.helper), self.store(self.worker).rechecked)
        self.assertIn(str(self.extra), self.store(self.main).rechecked)
        for path in (self.main, self.other):
            for file in (self.extra, self.helper):
                self.assertEqual(self.store(path).sources[file], file.read_text())
        self.compare_fresh()

    def test_permissions_are_reloaded_before_borrowing(self):
        (self.root / "crank.toml").write_text("[permissions]\nproject = []\n")
        self.change(self.worker, self.worker.read_text().replace("amount() }", "amount() + 1 }"))
        self.assertIn(str(self.helper), self.store(self.worker).rechecked)
        self.compare_fresh(error=True)

    def test_new_dependency_is_discovered_before_borrowing(self):
        bonus = self.root / "bonus.crk"
        bonus.write_text("pub fn bonus() -> i32 { return 12 }\n")
        text = ("import helper.{amount}\nimport bonus.{bonus}\n"
                "pub fn value() -> i32 { return amount() + bonus() }\n")
        self.change(self.worker, text)
        for file in (self.main, self.worker, self.other):
            self.assertEqual(self.store(file).sources[bonus], bonus.read_text())
        self.compare_fresh()

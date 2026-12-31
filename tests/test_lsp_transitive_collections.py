"""Saved dependency manifests must invalidate open graphs even without a watcher."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling import lsp_server as lsp


MODE = "[resolution]\ntransitive = true\n"
ROOTS = '[collections]\nparser = "../parser"\n'
GRANTS = '[permissions]\nproject = ["output"]\n'
TOKEN = '[collections]\ntokens = "../tokens"\n'
MAIN = 'import "core:bytes"\nimport "tokens:item"\nfn main() { print(item.value()) }\n'


class TransitiveEditor(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.write("app/main.crk", MAIN)
        self.config = self.write("app/crank.toml", MODE + ROOTS + GRANTS)
        self.parser = self.write("parser/crank.toml", TOKEN)
        self.item = self.write("tokens/item.crk", "pub fn value() -> i32 { return 7 }\n")
        self.leaf = self.item.with_name("crank.toml")
        self.lock = self.entry.with_name("crank.lock")
        output = []
        self.assertEqual(lock_command(self.entry, out=output.append), 0, output)
        self.document = {"uri": self.entry.as_uri()}
        self.params = {"textDocument": self.document, "position": {"line": 2, "character": 24}}

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def open(self, stores=2):
        server = lsp.Server(BytesIO(), stores=stores)
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**self.document, "text": self.entry.read_text()}}})
        return server

    def query(self, server, method="definition"):
        return server.handle({"method": "textDocument/" + method, "params": self.params})

    def compare(self, server, expected):
        answer = self.query(server)
        fresh = self.open(0)
        self.assertEqual(server.published, fresh.published)
        self.assertEqual(answer, self.query(fresh))
        if expected is None:
            self.assertIsNone(answer)
            self.assertTrue(any(server.published[str(self.entry)].values()))
        else:
            self.assertEqual(answer[0]["uri"], expected.as_uri())
            self.assertFalse(any(server.published[str(self.entry)].values()))
            self.assertEqual(self.query(server, "references"), self.query(fresh, "references"))

    def test_unwatched_leaf_failure_recovery_and_relocation(self):
        original = self.lock.read_bytes()
        for limit in (0, 2):
            with self.subTest(stores=limit):
                server = self.open(limit)
                self.assertEqual(bool(server.stores.held), bool(limit))
                self.compare(server, self.item)
                self.leaf.write_text('[collections]\ngone = "../missing"\n')
                self.compare(server, None)
                self.leaf.unlink()
                self.compare(server, self.item)
                other = self.write("other/item.crk", self.item.read_text())
                self.parser.write_text(TOKEN.replace("../tokens", "../other"))
                self.compare(server, other)
                self.parser.write_text(TOKEN)
                self.compare(server, self.item)
                self.assertEqual(self.lock.read_bytes(), original)
                server.handle({"method": "textDocument/didClose", "params": {"textDocument": self.document}})
                self.assertFalse(server.transitive_entries)

    def test_redundant_edge_and_nested_lock_do_not_recheck_the_entry(self):
        server = self.open()
        self.compare(server, self.item)
        self.leaf.write_text('[collections]\nparser = "../parser"\n')
        self.write("parser/crank.lock", "nested locks have no authority")
        with patch.object(server, "_refresh_entries", side_effect=AssertionError):
            self.assertEqual(self.query(server)[0]["uri"], self.item.as_uri())

    def test_saved_dependency_conflict_clears_stale_navigation_and_repair_restores_it(self):
        server = self.open()
        self.write("rival/item.crk", self.item.read_text())
        self.leaf.write_text(TOKEN.replace("../tokens", "../rival"))
        server.handle({"method": "workspace/didChangeWatchedFiles", "params": {
            "changes": [{"type": 1, "uri": self.leaf.as_uri()}]}})
        self.assertTrue(any(server.published[str(self.entry)].values()))
        self.compare(server, None)
        self.leaf.write_text("")
        server.handle({"method": "textDocument/didSave", "params": {"textDocument": {"uri": self.leaf.as_uri()}}})
        self.assertFalse(any(server.published[str(self.entry)].values()))
        self.compare(server, self.item)

    def test_policy_and_lock_belong_to_entry(self):
        server = self.open()
        self.parser.write_text(TOKEN + GRANTS)
        self.config.write_text(MODE + ROOTS + "[permissions]\n")
        self.query(server)
        self.assertEqual(server.published, self.open(0).published)
        self.assertIn("E410", [d["code"] for group in server.published[str(self.entry)].values() for d in group])
        self.config.write_text(MODE + ROOTS + GRANTS)
        self.compare(server, self.item)
        self.lock.write_text("invalid lock")
        self.compare(server, None)
        self.assertEqual(self.lock.read_text(), "invalid lock")

    def test_unimported_branch_still_invalidates_diagnostics(self):
        self.entry.write_text('import "core:bytes"\nfn main() {}\n')
        self.lock.unlink()
        for limit in (0, 2):
            with self.subTest(stores=limit):
                server = self.open(limit)
                self.assertFalse(any(server.published[str(self.entry)].values()))
                self.leaf.write_text('[collections]\ngone = "../missing"\n')
                self.query(server)
                self.assertEqual(server.published, self.open(0).published)
                self.assertTrue(any(server.published[str(self.entry)].values()))
                self.leaf.unlink()
                self.query(server)
                self.assertFalse(any(server.published[str(self.entry)].values()))

    def test_direct_mode_has_no_graph_probe(self):
        self.config.write_text(ROOTS + 'tokens = "../tokens"\n' + GRANTS)
        self.leaf.write_text('[collections]\ngone = "../missing"\n')
        server = self.open()
        self.assertFalse(server.transitive_entries)
        with patch.object(server, "_refresh_graphs", side_effect=AssertionError):
            self.assertEqual(self.query(server)[0]["uri"], self.item.as_uri())

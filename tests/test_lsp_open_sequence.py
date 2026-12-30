"""Reusing an application check for several consecutive dependency opens."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


class OpenSequenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        (root / "crank.toml").write_text("")
        self.main, self.first, self.second, self.helper = [
            root / f"{stem}.crk" for stem in ("main", "worker", "other", "helper")]
        self.main.write_text('import "core:bytes"\nimport "project:worker"\nimport "project:other"\n'
                             'fn main() { print(worker.value() + other.value()) }\n')
        for path in (self.first, self.second):
            path.write_text('import "project:helper"\npub fn value() -> i32 { return helper.number() }\n')
        self.helper.write_text('pub fn number() -> i32 { return 7 }\n')
        self.server = Server(io.BytesIO(), stores=3)
        self.control = Server(io.BytesIO(), stores=0)

    def open(self, file):
        for server in (self.server, self.control):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": file.as_uri(), "text": file.read_text()}}})
        self.assertEqual(self.server.published, self.control.published)

    def compare(self):
        for method in ("definition", "references", "hover"):
            request = {"method": "textDocument/" + method, "params": {
                "textDocument": {"uri": self.second.as_uri()},
                "position": {"line": 1, "character": 39}}}
            expected = self.control.handle(request)
            self.assertTrue(expected)
            self.assertEqual(self.server.handle(request), expected)

    def test_only_the_new_entry_needs_checking(self):
        with patch.object(self.server, "_analyse", wraps=self.server._analyse) as ordinary:
            for file in (self.main, self.first, self.second):
                self.open(file)
            ordinary.assert_not_called()
        held = self.server.stores.held
        for path in (self.first, self.second):
            store = held[str(path)][0]
            self.assertEqual(store.rechecked, [str(path)])
            self.assertIsNot(store.modules[self.helper], held[str(self.main)][0].modules[self.helper])
        self.compare()

    def test_changed_dependency_before_third_open(self):
        self.open(self.main)
        self.open(self.first)
        self.helper.write_text("// moved\n" + self.helper.read_text())
        self.open(self.second)
        self.compare()

    def test_fault_in_dependency_before_third_open(self):
        self.open(self.main)
        self.open(self.first)
        self.helper.write_text('pub fn number() -> i32 { return false }\n')
        self.open(self.second)
        self.assertTrue(self.server.published[str(self.second)][str(self.helper)])
        self.assertNotIn(str(self.second), self.server.stores.held)

    def test_edit_before_first_navigation(self):
        for file in (self.main, self.first, self.second):
            self.open(file)
        for server in (self.server, self.control):
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": self.second.as_uri()},
                "contentChanges": [{"text": self.second.read_text().replace("number()", "number() + 1")}]}})
        self.assertEqual(self.server.published, self.control.published)
        self.compare()

    def test_full_store_keeps_the_earlier_entries(self):
        self.server = Server(io.BytesIO(), stores=2)
        self.open(self.main)
        self.open(self.first)
        self.open(self.second)
        self.assertEqual(list(self.server.stores.held), [str(self.main), str(self.first)])
        self.compare()

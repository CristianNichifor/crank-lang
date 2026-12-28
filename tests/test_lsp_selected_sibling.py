"""Workspace references through selected imports can seed the first edit."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_index import SiblingStore
from crank_lang.tooling.lsp_server import Server


class SelectedSiblingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.main = root / "main.crk"
        self.main.write_text("import worker.{value}\nfn main() { print(value()) }\n")
        self.worker = root / "worker.crk"
        self.worker.write_text("import helper.{number}\npub fn value() -> i32 { return number() }\n")
        self.helper = root / "helper.crk"
        self.helper.write_text("pub fn number() -> i32 { return 7 }\n")
        self.clients = [root / name for name in ("a.crk", "b.crk")]
        for client in self.clients:
            client.write_text("import worker.{value}\nfn extra() -> i32 { return value() }\n")
        self.params = {"textDocument": {"uri": self.main.as_uri()},
                       "position": {"line": 1, "character": 18}}

    def open(self, stores, text):
        server = Server(io.BytesIO(), stores=stores)
        for path, source in ((self.main, self.main.read_text()), (self.worker, text)):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": source}}})
        return server

    def test_selected_importers_share_one_slot_and_seed_both_open_entries(self):
        original = self.worker.read_text()
        server = self.open(2, original)
        sites = server.references(self.params)
        self.assertEqual(sites, self.open(0, original).references(self.params))
        self.assertEqual({site["uri"] for site in sites},
                         {path.as_uri() for path in (self.main, self.worker, *self.clients)})
        self.assertEqual(set(server.reference_stores.held), {str(self.clients[0])})
        self.assertIn(str(self.clients[1]), server.scanned)
        sibling = server.reference_stores.held[str(self.clients[0])][0]
        changed = "\n" + original
        server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": changed}]}})
        for path in (self.worker, self.main):
            store = server.stores.held[str(path)][0]
            self.assertNotIn(str(self.helper), store.rechecked)
            self.assertIsNot(store.held, sibling.held)
            self.assertIs(store.held[self.helper], sibling.held[self.helper])
            self.assertEqual(store.sources[self.worker], changed)
        fresh = self.open(0, changed)
        self.assertEqual(server.published, fresh.published)
        self.assertEqual(server.references(self.params), fresh.references(self.params))
        self.assertEqual(len(server.reference_stores.held), 1)

    def test_equal_bytes_in_new_buffer_keep_crlf_after_disk_read(self):
        text = self.helper.read_text().replace("\n", "\r\n")
        self.helper.write_bytes(text.encode())
        server = self.open(2, self.worker.read_text())
        server.references(self.params)
        sibling = server.reference_stores.held[str(self.clients[0])][0]
        self.assertNotEqual(sibling.sources[self.helper], text)
        buffers = {**server.documents, str(self.helper): text}
        edited = SiblingStore(self.worker, buffers, sibling=sibling)
        edited.check_resident()
        self.assertEqual(edited.sources[self.helper], text)
        self.assertIn(str(self.helper), edited.rechecked)

    def test_same_stem_in_another_folder_does_not_claim_slot(self):
        nested = self.worker.parent / "other"
        nested.mkdir()
        client = nested / "client.crk"
        source = self.clients[0].read_text()
        self.assertFalse(Server._direct_import(str(client), source, str(self.worker)))

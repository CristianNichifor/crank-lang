"""Workspace references follow disk resolution without file notifications."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


class WorkspaceResolutionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.provider = self.root / "provider.crk"
        self.importer = self.root / "main.crk"
        self.definition = "pub fn value() -> i32 { return 7 }\n"
        self.provider.write_text(self.definition)
        self.importer.write_text("import provider.{value}\nfn main() { print(value()) }\n")
        self.server = self.open_provider()

    def open_provider(self):
        server = Server(io.BytesIO())
        server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {
            "uri": self.provider.as_uri(), "text": self.definition,
        }}})
        return server

    def references(self, server):
        return server.references({"textDocument": {"uri": self.provider.as_uri()},
                                  "position": {"line": 0, "character": 9}})

    def check_references(self, *, importer_found):
        fresh = self.references(self.open_provider())
        self.assertEqual(self.importer.as_uri() in {location["uri"] for location in fresh}, importer_found)
        self.assertEqual(self.references(self.server), fresh)
        self.assertNotIn(str(self.importer), self.server.documents)

    def test_competing_target_provider_discards_cached_references_until_removed(self):
        self.check_references(importer_found=True)
        cached = self.server.scanned[str(self.importer)]
        self.check_references(importer_found=True)
        self.assertIs(self.server.scanned[str(self.importer)], cached)

        competing = self.root / "provider.native.crk"
        competing.write_text(self.definition)
        fresh = self.open_provider().analyse(str(self.importer), remember=False)
        self.assertEqual([diagnostic.code for diagnostic in fresh.grouped[str(self.importer)]], ["E298"])
        self.check_references(importer_found=False)
        invalid = self.server.scanned[str(self.importer)]
        self.assertEqual([diagnostic.code for diagnostic in invalid.grouped[str(self.importer)]], ["E298"])

        competing.unlink()
        self.check_references(importer_found=True)

    def test_new_target_sibling_can_break_an_unchanged_native_import(self):
        native = self.root / "helper.native.crk"
        native.write_text("pub fn increment() -> i32 { return 7 }\n")
        self.importer.write_text("import provider.{value}\nimport helper.{increment}\n"
                                 "fn main() { print(value() + increment()) }\n")
        self.check_references(importer_found=True)

        sibling = self.root / "helper.wasm.crk"
        sibling.write_text("pub fn increment() -> i64 { return 7 }\n")
        self.check_references(importer_found=False)
        failed = self.server.scanned[str(self.importer)]
        self.assertIn("E299", [d.code for items in failed.grouped.values() for d in items])

        sibling.write_text(native.read_text())
        self.check_references(importer_found=True)
        cached = self.server.scanned[str(self.importer)]
        self.check_references(importer_found=True)
        self.assertIs(self.server.scanned[str(self.importer)], cached)
        sibling.unlink()
        self.check_references(importer_found=True)
        self.assertNotIn(str(sibling), self.server.scanned[str(self.importer)].sources)

    def test_import_symlink_retarget_discards_cached_references(self):
        alias = self.root / "alias.crk"
        alternate = self.root / "alternate.crk"
        alternate.write_text(self.definition)
        self.importer.write_text("import alias.{value}\nfn main() { print(value()) }\n")
        try:
            alias.symlink_to(self.provider)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlinks are unavailable: {exc}")

        self.check_references(importer_found=True)
        alias.unlink()
        alias.symlink_to(alternate)
        self.check_references(importer_found=False)
        alias.unlink()
        alias.symlink_to(self.provider)
        self.check_references(importer_found=True)

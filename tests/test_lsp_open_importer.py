"""A dependency open can reuse the importer check only after fresh discovery."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import OverlayLoader, Server


class OpenImporterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        project, lib = root / "app", root / "lib"
        project.mkdir()
        lib.mkdir()
        self.config = project / "crank.toml"
        self.config.write_text('[collections]\nlib = "../lib"\n[permissions]\nproject = ["output"]\n')
        self.main = project / "main.crk"
        self.main.write_text('import "lib:amount"\nfn main() { print(amount.value()) }\n')
        self.amount = lib / "amount.crk"
        self.amount.write_bytes(b"pub fn value() -> i32 { return 7 }\n")
        self.server = Server(io.BytesIO())

    def open(self, file):
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": file.as_uri(), "text": file.read_text()}}})

    def prime(self):
        self.assertEqual(lock_command(self.main.parent, out=lambda _: None), 0)
        self.open(self.main)
        self.assertEqual(self.codes(), [])

    def codes(self):
        return [d.code for group in self.server.analyses[str(self.main)].grouped.values() for d in group]

    def test_open_only_checks_the_new_entry_when_discovery_agrees(self):
        self.prime()
        checked = []
        check = OverlayLoader.check

        def record(loader, *args, **kwargs):
            checked.append(loader._entry)
            return check(loader, *args, **kwargs)

        with patch.object(OverlayLoader, "check", record):
            self.open(self.amount)
        self.assertEqual(checked, [self.amount])
        self.assertEqual(self.codes(), [])

    def test_open_reloads_changed_manifest_without_a_watcher_notification(self):
        self.prime()
        self.config.write_text(self.config.read_text().replace('["output"]', '[]'))
        self.open(self.amount)
        self.assertEqual(self.codes(), ["E410"])

    def test_collection_remap_with_identical_text_moves_the_definition(self):
        self.prime()
        new = self.amount.parent.with_name("replacement") / self.amount.name
        new.parent.mkdir()
        new.write_bytes(self.amount.read_bytes())
        self.config.write_text(self.config.read_text().replace("../lib", "../replacement"))
        self.assertEqual(lock_command(self.main.parent, out=lambda _: None), 0)
        self.open(self.amount)
        self.assertEqual(self.codes(), [])
        definition, = self.server.definition({"textDocument": {"uri": self.main.as_uri()},
                                              "position": {"line": 1, "character": 26}})
        self.assertEqual(definition["uri"], new.as_uri())

    def test_open_checks_saved_pin_against_the_buffer_bytes(self):
        self.amount.write_bytes(self.amount.read_bytes().replace(b"\n", b"\r\n"))
        self.prime()
        # The editor normalizes CRLF to LF, just as the disk reader did.
        self.open(self.amount)
        self.assertEqual(self.codes(), ["E802"])

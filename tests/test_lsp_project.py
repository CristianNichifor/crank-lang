"""LSP project configuration and pins must follow the entry's own manifest."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import Server


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.server = Server(io.BytesIO())
        self.server.initialize({"rootUri": self.root.as_uri()})
        self.write("crank.toml", '[workspace]\nmembers = ["a", "b"]\n')
        self.source = 'pub fn cost() -> i32 { return 12 }\n'
        self.lib = self.write("rates/price.crk", self.source)
        self.manifest = '[collections]\nrates = "../rates"\n[permissions]\nproject = ["output"]\n'
        self.entries = []
        for member in ("a", "b"):
            self.write(f"{member}/crank.toml", self.manifest)
            main = self.write(f"{member}/main.crk", 'import "rates:price"\nfn main() { print(price.cost()) }\n')
            self.entries.append(main)
            self.pin(main)
            self.notify(main, "didOpen", main.read_text())
            self.assertEqual(self.codes(main), [])

    def pin(self, main):
        self.assertEqual(lock_command(main.parent, out=lambda _: None), 0)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def notify(self, path, kind, text=None):
        document = {"uri": path.as_uri()}
        params = {"textDocument": document}
        if kind == "didOpen":
            document["text"] = text
        elif kind == "didChange":
            params["contentChanges"] = [{"text": text}]
        self.server.handle({"method": "textDocument/" + kind, "params": params})

    def codes(self, entry):
        return [d.code for group in self.server.analyses[str(entry)].grouped.values() for d in group]

    def watched(self, path):
        self.server.handle({"method": "workspace/didChangeWatchedFiles",
                            "params": {"changes": [{"type": 2, "uri": path.as_uri()}]}})

    def test_unsaved_pinned_source_cannot_borrow_the_disk_digest(self):
        a, b = self.entries
        self.notify(self.lib, "didOpen", self.source)
        self.notify(self.lib, "didChange", self.source.replace("12", "17"))
        for main in self.entries:
            self.assertEqual(self.codes(main), ["E802"])
        self.assertEqual(self.lib.read_text(), self.source)
        self.notify(self.lib, "didClose")
        self.assertEqual((self.codes(a), self.codes(b)), ([], []))

    def test_configuration_saves_recheck_only_with_persisted_authority(self):
        a, b = self.entries
        config = self.write("a/crank.toml", self.manifest.replace('["output"]', '[]'))
        self.notify(config, "didSave")
        self.assertEqual((self.codes(a), self.codes(b)), (["E410"], []))
        self.notify(config, "didOpen", self.manifest)
        self.notify(config, "didChange", self.manifest)
        self.assertNotIn(str(config), self.server.documents)
        self.notify(a, "didChange", a.read_text())
        self.assertEqual(self.codes(a), ["E410"])
        self.write("a/crank.toml", self.manifest)
        self.watched(config)
        self.assertEqual(self.codes(a), [])

    def test_saved_lock_and_watched_source_recover_per_member(self):
        a, b = self.entries
        self.lib.write_bytes(self.source.replace("12", "17").encode())
        self.watched(self.lib)
        self.assertEqual((self.codes(a), self.codes(b)), (["E802"], ["E802"]))
        self.pin(a)
        self.notify(a.parent / "crank.lock", "didSave")
        self.assertEqual((self.codes(a), self.codes(b)), ([], ["E802"]))
        self.pin(b)
        self.watched(b.parent / "crank.lock")
        self.assertEqual(self.codes(b), [])

    def test_pins_compare_exact_overlay_bytes_including_line_endings(self):
        a, b = self.entries
        crlf = self.source.replace("\n", "\r\n")
        self.lib.write_bytes(crlf.encode())
        self.pin(a)
        self.watched(self.lib)
        self.assertEqual((self.codes(a), self.codes(b)), ([], ["E802"]))
        self.notify(self.lib, "didOpen", crlf)
        self.assertEqual((self.codes(a), self.codes(b)), ([], ["E802"]))
        self.notify(self.lib, "didChange", self.source)
        self.assertEqual((self.codes(a), self.codes(b)), (["E802"], []))
        self.notify(self.lib, "didClose")
        self.assertEqual((self.codes(a), self.codes(b)), ([], ["E802"]))

    def test_manifest_switch_drops_old_collection_and_uses_unsaved_entry(self):
        a, b = self.entries
        self.notify(a, "didChange", a.read_text().replace("price.cost()", "price.cost() + 1"))
        replacement = self.write("prices/price.crk", self.source.replace("12", "17"))
        config = self.write("a/crank.toml", self.manifest.replace("../rates", "../prices"))
        self.notify(config, "didSave")
        self.assertEqual((self.codes(a), self.codes(b)), (["E802"], []))
        self.pin(a)
        self.watched(a.parent / "crank.lock")
        self.assertEqual(self.codes(a), [])
        sources = self.server.analyses[str(a)].sources
        self.assertIn("price.cost() + 1", sources[str(a)])
        self.assertIn(str(replacement), sources)
        self.assertNotIn(str(self.lib), sources)
        self.assertIn(str(self.lib), self.server.analyses[str(b)].sources)

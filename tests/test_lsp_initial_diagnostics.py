"""Initial main.crk diagnostics agree with an editor without module stores."""
import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server, read_message

PREFIX = 'import "core:bytes"\n'
VALID = PREFIX + "fn main() { print(1) }\n"
MOVED = PREFIX + '''import "base:mem"
fn main() {}
fn twice() -> mem.Error!void {
    mut heap = system_allocator()
    let own = try buffer.reserve(u8, mut heap, 4)
    let other = move own
    let more = move own
}
'''


class InitialDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "main.crk"
        self.entry.write_text(VALID)
        self.manifest = self.root / "crank.toml"
        self.manifest.write_text("")
        self.servers = [Server(io.BytesIO(), stores=limit) for limit in (0, 1)]
        for server in self.servers:
            server.initial_store = True
            server.handle({"method": "initialize", "params": {"rootUri": self.root.as_uri()}})

    def send(self, method, text=None):
        messages = []
        for server in self.servers:
            document = {"uri": self.entry.as_uri()}
            params = {"textDocument": document}
            if method == "didOpen": document["text"] = text
            if method == "didChange": params["contentChanges"] = [{"text": text}]
            server.handle({"method": "textDocument/" + method, "params": params})
            server.finish_analyses(lambda: False)
            server.output.seek(0)
            messages.append(list(iter(lambda: read_message(server.output), None)))
            server.output.seek(0)
            server.output.truncate()
        self.assertEqual(*messages)
        return [d["code"] for item in messages[0] for d in item["params"]["diagnostics"]]

    def test_open_checks_ownership_on_save_when_no_permissions_are_set(self):
        self.assertEqual(self.send("didOpen", MOVED), [])
        self.entry.write_text(MOVED)
        self.assertEqual(self.send("didSave"), ["E160"])
        self.assertEqual(self.send("didChange", VALID), [])

    def test_unwatched_refresh_keeps_save_level_checks_until_edit_or_close(self):
        def query(expected):
            for server in self.servers:
                server.handle({"method": "textDocument/documentSymbol",
                               "params": {"textDocument": {"uri": self.entry.as_uri()}}})
                self.assertEqual([d["code"] for group in server.published[str(self.entry)].values()
                                  for d in group], expected)
                server.output.seek(0)
                server.output.truncate()

        self.send("didOpen", MOVED)
        self.entry.write_text(MOVED)
        self.assertEqual(self.send("didSave"), ["E160"])
        self.manifest.write_text("# rediscover\n")
        query(["E160"])
        self.assertEqual(self.send("didChange", MOVED + "\n"), [])
        self.manifest.write_text("# changed\n")
        query([])
        self.assertEqual(self.send("didSave"), ["E160"])
        self.send("didClose")
        self.assertEqual(self.send("didOpen", MOVED), [])
        self.manifest.write_text("# reopened\n")
        query([])

    def test_opening_an_import_preserves_ownership_checks_on_saved_importers(self):
        leaf = self.root / "leaf.crk"
        leaf.write_text("pub fn value() -> i32 { return 7 }\n")
        text = 'import leaf.{value}\n' + MOVED.replace("fn main() {}", "fn main() { print(value()) }")
        self.entry.write_text(text)
        self.send("didOpen", text)
        self.assertEqual(self.send("didSave"), ["E160"])
        for server in self.servers:
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": leaf.as_uri(), "text": leaf.read_text()}}})
            self.assertEqual([d["code"] for group in server.published[str(self.entry)].values()
                              for d in group], ["E160"])

    def test_permissions_require_ownership_diagnostics_already_on_open(self):
        self.manifest.write_text('[permissions]\nproject = ["output"]\n')
        self.assertEqual(self.send("didOpen", MOVED), ["E160"])
        self.assertEqual(self.send("didChange", VALID), [])

    def test_permission_fallback_honors_the_overlay_and_manifest_on_repair(self):
        self.manifest.write_text("[permissions]\nproject = []\n")
        self.entry.write_text(PREFIX + "fn main() {}\n")
        self.assertEqual(self.send("didOpen", VALID), ["E410"])
        self.assertNotIn(str(self.entry), self.servers[1].stores.held)
        self.manifest.write_text('[permissions]\nproject = ["output"]\n')
        self.entry.write_text(VALID)
        self.assertEqual(self.send("didSave"), [])

    def test_invalid_entry_is_parsed_again_after_each_repair(self):
        broken = PREFIX + "fn main( {\n"
        self.assertTrue(self.send("didOpen", broken))
        self.assertNotIn(str(self.entry), self.servers[1].stores.held)
        self.assertEqual(self.send("didChange", VALID), [])
        self.assertEqual(self.send("didChange", PREFIX + "fn main() { print(unknown) }\n"), ["E101"])
        self.assertEqual(self.send("didChange", VALID), [])

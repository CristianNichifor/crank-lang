"""Checked, opt-in insertion of mut at the argument token."""

import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


class MutActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.server = Server(io.BytesIO())

    def open(self, path, source):
        path.touch()
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": path.as_uri(), "text": source}}})

    def check_insertion(self, source, argument, *, cursor=False):
        self.open(self.entry, source)
        path, uri = str(self.entry), self.entry.as_uri()
        analysis = self.server.analysis(path)
        diagnostic, = analysis.grouped[path]
        self.assertEqual(diagnostic.code, "E111")
        current = self.server._diagnostic(analysis.line_index(path), diagnostic, analysis)
        point = current["range"]["start"]
        insertion = {"start": point, "end": point}
        request = {"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": uri}, "range": insertion if cursor else current["range"],
            "context": {"diagnostics": [current], "only": ["quickfix"]}}}
        action, = self.server.handle(request)
        self.assertEqual(action["title"], "Add mut to argument")
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], [current])
        self.assertEqual(action["edit"]["changes"], {uri: [{"range": insertion, "newText": "mut "}]})
        self.assertEqual(self.server.documents[path], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": uri}, "contentChanges": [{"range": insertion, "text": "mut "}]}})
        offset = source.rindex(argument)
        self.assertEqual(self.server.documents[path], source[:offset] + "mut " + source[offset:])
        self.assertFalse(any(self.server.analysis(path).grouped.values()))
        self.assertEqual(self.server.handle(request), [])

    def test_unicode_and_crlf_with_unsaved_import(self):
        api = self.entry.with_name("api.crk")
        api.write_text("pub fn set(n: i32, out: i32) {}")
        self.open(api, "pub fn set(n: i32, out: mut i32) { out = n }")
        self.check_insertion('import api.{set}\r\nfn main() { print("🌿") mut x = 1 set(2, x) }\r\n', "x", cursor=True)

    def test_positioned_read_keeps_try_offset_and_cleanup(self):
        self.check_insertion("""import "core:fs"
fn main(system: Host) -> fs.Error!void {
    mut file = try fs.open_path(system.anywhere, "right")
    defer fs.discard(move file)
    mut data = [1]u8 { 0 }
    let count = try fs.read_at(mut file, data, 0)
    print(count)
}
""", "data")

    def test_closure_specialization_preserves_source_argument(self):
        self.check_insertion("""fn id(value: i32) -> i32 { return value }
fn apply(f: ref fn(i32) -> i32, out: mut i32) { out = f(1) }
fn main() { mut x = 1 apply(id, x) }
""", "x")

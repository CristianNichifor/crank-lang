"""Checked, opt-in changes to mut at the argument token."""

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

    def check_action(self, source, argument, *, cursor=False, remove=False):
        path, uri = str(self.entry), self.entry.as_uri()
        if remove:
            # Exercise an edit after a valid check, including the incremental index.
            offset = source.rindex(argument)
            self.open(self.entry, source[:offset] + source[offset + len(argument):])
            self.server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": uri}, "contentChanges": [{"text": source}]}})
        else:
            self.open(self.entry, source)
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
        offset = source.rindex(argument)
        if remove:
            self.assertEqual(action["title"], "Remove mut from argument")
            end = offset + len(argument)
            replacement = ""
        else:
            self.assertEqual(action["title"], "Add mut to argument")
            end = offset
            replacement = "mut "
        span = self.server._range(analysis.line_index(path), offset, end)
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], [current])
        self.assertEqual(action["edit"]["changes"], {uri: [{"range": span, "newText": replacement}]})
        self.assertEqual(self.server.documents[path], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": uri}, "contentChanges": [{"range": span, "text": replacement}]}})
        self.assertEqual(self.server.documents[path], source[:offset] + replacement + source[end:])
        self.assertFalse(any(self.server.analysis(path).grouped.values()))
        self.assertEqual(self.server.handle(request), [])

    def test_unicode_and_crlf_with_unsaved_import(self):
        api = self.entry.with_name("api.crk")
        api.write_text("pub fn set(n: i32, out: i32) {}")
        self.open(api, "pub fn set(n: i32, out: mut i32) { out = n }")
        self.check_action('import api.{set}\r\nfn main() { print("🌿") mut x = 1 set(2, x) }\r\n', "x", cursor=True)

    def test_positioned_read_keeps_try_offset_and_cleanup(self):
        self.check_action("""import "core:fs"
fn main(system: Host) -> fs.Error!void {
    mut file = try fs.open_path(system.anywhere, "right")
    defer fs.discard(move file)
    mut data = [1]u8 { 0 }
    let count = try fs.read_at(mut file, data, 0)
    print(count)
}
""", "data")

    def test_storage_intrinsic_preserves_existing_try(self):
        self.check_action("""import "base:mem"
fn append(xs: mut Buffer(u8)) -> mem.Error!void {
    try buffer.push(xs, 7)
}
fn main() {}
""", "xs")

    def test_closure_specialization_preserves_source_argument(self):
        self.check_action("""fn id(value: i32) -> i32 { return value }
fn apply(f: ref fn(i32) -> i32, out: mut i32) { out = f(1) }
fn main() { mut x = 1 apply(id, x) }
""", "x")

    def test_remove_on_imported_scalar_with_unsaved_signature(self):
        api = self.entry.with_name("api.crk")
        api.write_text("pub fn use_number(n: mut i32) { n += 1 }")
        self.open(api, "pub fn use_number(n: i32) { print(n) }")
        self.check_action('import api.{use_number}\r\nfn main() { print("🌿") mut x = 1 use_number(mut\tx) }\r\n',
                          "mut\t", cursor=True, remove=True)

    def test_remove_on_slice_keeps_surrounding_comment_and_other_mut(self):
        self.check_action("""fn copy_first(out: mut i32, items: []i32) { out = items[0] }
fn main() {
    mut n = 0
    mut xs = [1]i32 { 4 }
    copy_first(mut n, // keep
        mut xs)
    xs[0] = n
}
""", "mut ", remove=True)

"""A mode diagnostic alone does not establish that adding or removing mut is safe."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


class MutArgumentRefusals(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        entry = Path(directory.name).resolve() / "main.crk"
        entry.touch()
        self.path = str(entry)
        self.uri = entry.as_uri()
        self.server = Server(io.BytesIO())

    def request(self, source):
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": self.uri, "text": source}}})
        analysis = self.server.analysis(self.path)
        error, = analysis.grouped[self.path]
        self.assertEqual(error.code, "E111")
        diagnostic = self.server._diagnostic(analysis.line_index(self.path), error)
        return {"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.uri}, "range": diagnostic["range"],
            "context": {"diagnostics": [diagnostic], "only": ["quickfix"]}}}

    def assert_rejected(self, source, code):
        request = self.request(source)
        # Verify the exact edit would expose the intended second error.
        edited = source.replace("update(x", "update(mut x")
        candidate = self.server.analyse_overlay(self.path, {self.path: edited})
        self.assertIn(code, [d.code for d in candidate.grouped[self.path]])
        self.assertEqual(self.server.handle(request), [])
        self.assertEqual(self.server.documents[self.path], source)

    def test_immutable_binding(self):
        self.assert_rejected("fn update(value: mut i32) { value += 1 }\n"
                             "fn main() { let x = 1 update(x) }", "E110")

    def test_overlapping_arguments(self):
        self.assert_rejected("fn update(a: mut i32, b: mut i32) { a += b }\n"
                             "fn main() { mut x = 1 update(x, mut x) }", "E112")

    def test_view_live_after_call(self):
        self.assert_rejected("fn update(data: mut []u8) { data[0] = 2 }\n"
                             "fn main() { mut x = [1]u8 { 1 } let bytes = view(x) update(x) print(bytes[0]) }",
                             "E172")

    def test_unconsumed_file(self):
        self.assert_rejected('import "core:fs"\n'
                             'fn update(value: mut i32) { value += 1 }\n'
                             'fn main(host: Host) -> fs.Error!void {\n'
                             '    mut file = try fs.open_path(host.anywhere, "sample")\n'
                             '    mut x = 1 update(x)\n'
                             '}', "E331")

    def test_unavailable_recheck(self):
        request = self.request("fn update(value: mut i32) { value += 1 }\n"
                               "fn main() { mut x = 1 update(x) }")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.server.handle(request), [])
        action, = self.server.handle(request)
        self.assertEqual(action["title"], "Add mut to argument")

    def test_removal_requires_a_supported_parameter_and_simple_argument(self):
        for declaration, body in (
            ("fn show(comptime T: Type, n: T) {}", "mut x = 1 show(mut x)"),
            ("type Box { n: i32 } fn show(b: Box) {}", "mut x = Box { n: 1 } show(mut x)"),
            ("type Box { n: i32 } fn show(n: i32) {}", "mut x = Box { n: 1 } show(mut x.n)"),
            ("fn show(n: i32) {}", "mut x = [1]i32 { 1 } show(mut x[0])"),
            ("fn show(n: i32) {}", "mut x = 1 show(mut // keep this\n x)"),
            ("fn show(n: i32) {}", "mut x = 1 show(mut\n x)"),
        ):
            with self.subTest(declaration=declaration, body=body):
                source = declaration + "\nfn main() { " + body + " }"
                request = self.request(source)
                # A clean recheck alone would allow all these deletions.
                edited = source.replace("show(mut", "show(")
                checked = self.server.analyse_overlay(self.path, {self.path: edited})
                self.assertFalse(any(checked.grouped.values()))
                self.assertEqual(self.server.handle(request), [])

    def test_removal_cannot_supply_a_borrow_or_transfer_ownership(self):
        for source in (
            "fn show(n: ref i32) {} fn main() { mut x = 1 show(mut x) }",
            'import "base:atomic"\nfn main() { let x = atomic.cell(u32, 0) '
            'print(atomic.load(mut x, atomic.MemoryOrder.relaxed)) }',
            'import "base:mem"\nfn consume(data: Buffer(u8)) {}\n'
            'fn main() -> mem.Error!void { mut heap = system_allocator() '
            'mut data = try buffer.reserve(u8, mut heap, 1) consume(mut data) }',
        ):
            with self.subTest(source=source):
                self.assertEqual(self.server.handle(self.request(source)), [])

    def test_removal_would_alias_a_writable_slice(self):
        source = ("fn copy(src: []u8, dest: mut []u8) { dest[0] = src[0] }\n"
                  "fn main() { mut x = [1]u8 { 1 } copy(mut x, mut x) }")
        request = self.request(source)
        edited = source.replace("copy(mut x", "copy(x")
        checked = self.server.analyse_overlay(self.path, {self.path: edited})
        self.assertIn("E112", [d.code for d in checked.grouped[self.path]])
        self.assertEqual(self.server.handle(request), [])

    def test_removal_rechecks_unsaved_signature_with_same_diagnostic(self):
        api = Path(self.path).with_name("api.crk")
        api.write_text("pub fn show(n: i32) {}")
        request = self.request("import api.{show}\nfn main() { mut x = 1 show(mut x) }")
        action, = self.server.handle(request)
        self.assertEqual(action["title"], "Remove mut from argument")
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": api.as_uri(), "text": "pub fn show(comptime T: Type, n: T) {}"}}})
        # The call still reports E111 at exactly the old location, but the
        # declaration no longer promises a scalar parameter.
        analysis = self.server.analysis(self.path)
        diagnostic, = analysis.grouped[self.path]
        self.assertEqual(self.server._diagnostic(analysis.line_index(self.path), diagnostic),
                         request["params"]["context"]["diagnostics"][0])
        self.assertEqual(self.server.handle(request), [])

    def test_removal_needs_a_completed_recheck(self):
        request = self.request("fn show(n: i32) {} fn main() { mut x = 1 show(mut x) }")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.server.handle(request), [])
        action, = self.server.handle(request)
        self.assertEqual(action["title"], "Remove mut from argument")

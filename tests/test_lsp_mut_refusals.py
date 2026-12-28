"""A missing mut marker alone does not establish that the call is safe."""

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

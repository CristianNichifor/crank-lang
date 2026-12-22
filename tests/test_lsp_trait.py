"""Checked quick fixes against the open module graph."""

import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


class TraitActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.server = Server(io.BytesIO())

    def open(self, path, text):
        path.touch()
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": path.as_uri(), "text": text}}})

    def diagnostics(self):
        path = str(self.entry)
        analysis = self.server.analysis(path)
        return [self.server._diagnostic(analysis.line_index(path), d) for d in analysis.grouped[path]]

    def actions(self, diagnostics, only=None):
        return self.server.handle({"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.entry.as_uri()}, "context": {"diagnostics": diagnostics, "only": only}}})

    def apply(self):
        diagnostics = self.diagnostics()
        self.assertIn("E222", [d["code"] for d in diagnostics])
        action, = self.actions(diagnostics)
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        uri = self.entry.as_uri()
        self.assertEqual(list(action["edit"]["changes"]), [uri])
        edit, = action["edit"]["changes"][uri]
        self.assertEqual(edit["range"]["start"], edit["range"]["end"])
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": uri}, "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
        self.assertEqual(self.diagnostics(), [])
        self.assertEqual(self.actions(diagnostics), [])
        return edit["newText"]

    def test_fill_only_required_methods(self):
        self.open(self.entry, """trait Meter {
    fn value(self: ref Self) -> i32
    fn reset(self: mut Self)
    fn ok(self: ref Self) -> bool { return true }
    fn count(self: ref Self) -> usize
}
type Gauge { n: i32 }
impl Meter for Gauge {
    fn count(self: ref Self) -> usize { return 1 }
}
""")
        text = self.apply()
        self.assertIn('fn value(self: ref Self) -> i32', text)
        self.assertIn('fn reset(self: mut Self)', text)
        self.assertEqual(text.count('assert(false)'), 2)
        self.assertNotIn('fn ok', text)
        self.assertNotIn('fn count', text)

    def test_unsaved_import_and_crlf(self):
        api = self.entry.with_name('api.crk')
        api.write_text('pub trait Meter { fn reset(self: mut Self) }')
        self.open(self.entry, 'import api.{Meter}\r\ntype Gauge {}\r\nimpl Meter for Gauge {}\r\n')
        stale = self.diagnostics()
        self.open(api, 'pub trait Meter { fn active(self: ref Self) -> bool }')
        self.assertEqual(self.actions(stale), [])
        text = self.apply()
        self.assertIn('fn active(self: ref Self) -> bool', text)
        self.assertIn('return false\r\n', text)

    def test_refuse_ownership_failures_or_unknown_return(self):
        for source in (
            'trait Get { fn get(self: ref Self) -> ref i32 }\n'
            'type Gauge { n: i32 }\nimpl Get for Gauge {}',
            'import "base:cleanup"\ntype File { bytes: Buffer(u8) }\n'
            'impl cleanup.MustConsume for File {}\n'
            'trait Close { fn close(self: Self) }\nimpl Close for File {}',
        ):
            with self.subTest(source=source):
                self.open(self.entry, source)
                current = self.diagnostics()
                self.assertEqual(current[0]["code"], "E222")
                self.assertEqual(self.actions(current), [])

    def test_wrong_method_and_unrelated_filters(self):
        source = 'trait T { fn f(self: ref Self) }\ntype A {}\nimpl T for A { fn wrong(self: ref Self) {} }'
        self.open(self.entry, source)
        self.assertEqual(self.diagnostics()[0]['code'], 'E222')
        self.assertEqual(self.actions(self.diagnostics()), [])
        self.open(self.entry, source.replace('fn wrong(self: ref Self) {}', ''))
        self.assertEqual(self.actions(self.diagnostics(), ['source']), [])
        self.assertIn('fn f', self.apply())

    def test_typed_error_and_float(self):
        self.open(self.entry, 'error Bad { Empty }\n'
                  'trait Read { fn read(self: ref Self) -> Bad!f64 }\n'
                  'type Item {}\nimpl Read for Item {}')
        self.assertIn('return 0.0', self.apply())

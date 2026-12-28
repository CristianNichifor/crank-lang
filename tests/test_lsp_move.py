"""Request ownership transfers only from current save-time diagnostics."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


OWNER = """import "base:cleanup"
type Own { n: i32 }
impl cleanup.Cleanup for Own { fn cleanup(self: mut Own) {} }
fn take(item: Own) {}
"""
MAIN = OWNER + "fn main() { let item = Own { n: 1 } "


class MoveActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.path, self.uri = str(self.entry), self.entry.as_uri()
        self.server = Server(io.BytesIO())

    def send(self, method, **params):
        return self.server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": self.uri}, **params}})

    def request(self, source):
        self.entry.write_text(source, encoding="utf-8", newline="")
        self.send("didOpen", textDocument={"uri": self.uri, "text": source})
        self.send("didSave")
        analysis = self.server.analysis(self.path)
        error, = analysis.grouped[self.path]
        self.assertEqual(error.code, "E160")
        current = self.server._diagnostic(analysis.line_index(self.path), error, analysis)
        point = current["range"]["start"]
        return {"range": {"start": point, "end": point},
                "context": {"diagnostics": [current], "only": ["quickfix"]}}

    def check_fix(self, source, name="item"):
        request = self.request(source)
        action, = self.send("codeAction", **request)
        self.assertEqual(action["title"], "Transfer ownership with move")
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], request["context"]["diagnostics"])
        span = request["range"]
        self.assertEqual(action["edit"]["changes"], {self.uri: [{"range": span, "newText": "move "}]})
        self.assertEqual(self.server.documents[self.path], source)
        self.send("didChange", contentChanges=[{"range": span, "text": "move "}])
        offset = source.rindex(name)
        self.assertEqual(self.server.documents[self.path], source[:offset] + "move " + source[offset:])
        self.send("didSave")
        self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
        self.assertEqual(self.send("codeAction", **request), [])

    def test_consuming_call_with_crlf_and_unicode(self):
        self.check_fix(MAIN.replace("\n", "\r\n") + 'print("🌿") take(item) }\r\n')

    def test_return_owner(self):
        self.check_fix(OWNER + "fn build() -> Own { let item = Own { n: 2 } return item }")

    def test_initializer(self):
        self.check_fix(MAIN + "let next = item print(next.n) }")

    def test_deferred_file_discard(self):
        self.check_fix('import "core:fs"\nfn main(host: Host) -> fs.Error!void {\n'
                       '    mut file = try fs.open_path(host.anywhere, "sample")\n'
                       '    defer fs.discard(file)\n}', "file")

    def test_later_use_or_deferred_transfer_would_fail(self):
        for body in ("take(item) print(item.n)", "defer take(move item) take(item)"):
            with self.subTest(body=body):
                source = MAIN + body + " }"
                request = self.request(source)
                candidate = source.replace("take(item)", "take(move item)")
                checked = self.server.analyse_overlay(self.path, {self.path: candidate})
                self.assertIn("E160", [d.code for d in checked.grouped[self.path]])
                self.assertEqual(self.send("codeAction", **request), [])
                self.assertEqual(self.server.documents[self.path], source)

    def test_cannot_transfer_borrowed_parameter(self):
        request = self.request(OWNER + "fn give(item: mut Own) { take(item) }")
        self.assertEqual(self.send("codeAction", **request), [])

    def test_record_field_needs_a_manual_edit(self):
        request = self.request(OWNER + "type Box { item: Own } fn main() { let item = Own { n: 1 } "
                               "let other = Box { item: item } }")
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.send("codeAction", **request), [])
            check.assert_not_called()

    def test_already_moved_diagnostic_is_never_an_insertion_site(self):
        request = self.request(MAIN + "take(move item) take(item) }")
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.send("codeAction", **request), [])
            check.assert_not_called()

    def test_refuse_incomplete_ownership_check_and_stale_request(self):
        request = self.request(MAIN + "take(item) }")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.send("codeAction", **request), [])
        self.send("didChange", contentChanges=[{"text": MAIN + "take(move item) }"}])
        self.assertEqual(self.send("codeAction", **request), [])

"""A mut []T argument written as mut view(name) can be changed to the storage itself."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


RAISE = "fn raise(items: mut []i32) { items[0] += 1 }\r\n"


class StorageArgumentActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        entry = Path(directory.name).resolve() / "main.crk"
        entry.touch()
        self.path, self.uri = str(entry), entry.as_uri()
        self.server = Server(io.BytesIO())

    def send(self, method, **params):
        return self.server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": self.uri}, **params}})

    def request(self, source):
        self.send("didOpen", textDocument={"uri": self.uri, "text": source})
        analysis = self.server.analysis(self.path)
        error, = analysis.grouped[self.path]
        self.assertEqual(error.code, "E110")
        current = self.server._diagnostic(analysis.line_index(self.path), error, analysis)
        return {"range": current["range"], "context": {"diagnostics": [current], "only": ["quickfix"]}}

    def declined(self, source, *, unchecked=False):
        request = self.request(source)
        if not unchecked:
            self.assertEqual(self.send("codeAction", **request), [])
            return
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.send("codeAction", **request), [])
            check.assert_not_called()

    def test_view_of_named_storage_is_replaced_by_the_name(self):
        written = "view(\ttable )"
        source = (RAISE + 'fn main() { print("🌿") mut table = [2]i32 { 1, 5 } raise(mut '
                  + written + ") print(table[0]) }\r\n")
        request = self.request(source)
        action, = self.send("codeAction", **request)
        self.assertEqual(action["title"], "Pass storage without view")
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], request["context"]["diagnostics"])
        offset = source.index(written)
        lines = self.server.analysis(self.path).line_index(self.path)
        span = self.server._range(lines, offset, offset + len(written))
        self.assertEqual(action["edit"]["changes"], {self.uri: [{"range": span, "newText": "table"}]})
        self.assertEqual(self.server.documents[self.path], source)
        self.send("didChange", contentChanges=[{"range": span, "text": "table"}])
        self.assertEqual(self.server.documents[self.path], source.replace(written, "table"))
        self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
        # The request is stale once the edit is applied.
        self.assertEqual(self.send("codeAction", **request), [])

    def test_storage_that_cannot_be_written_is_declined_by_the_check(self):
        for body in ("let table = [2]i32 { 1, 5 } raise(mut view(table))",
                     'let word = "ab" poke(mut view(word))'):
            with self.subTest(body=body):
                self.declined(RAISE + "fn poke(bytes: mut []u8) { bytes[0] = 65 }\r\nfn main() { " + body + " }")

    def test_comment_inside_the_view_is_kept(self):
        self.declined(RAISE + "fn main() { mut table = [2]i32 { 1, 5 } raise(mut view(table // keep\r\n)) }",
                      unchecked=True)

    def test_incomplete_check_offers_nothing(self):
        request = self.request(RAISE + "fn main() { mut table = [2]i32 { 1, 5 } raise(mut view(table)) }")
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.send("codeAction", **request), [])

    def test_immutable_binding_keeps_its_own_fix(self):
        request = self.request("fn main() { let x = 1 x = 2 }")
        action, = self.send("codeAction", **request)
        self.assertEqual(action["title"], "Make local binding mutable")


if __name__ == "__main__":
    unittest.main()

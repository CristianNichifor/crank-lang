"""E170 offers an explicit alias only when the full edited document checks."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


DIRECT = """type Store { count: i64 }
fn tally(store: mut Store) -> mut i64 { return mut store.count }
fn bump(store: mut Store) {
    mut count = tally(mut store)
    count += 1
}
fn main() {}
"""
MAP = """import "core:map"
fn add(counts: mut map.Map(u32), name: []u8, amount: u32) -> map.Error!void {
    mut entry = try map.get_or_add(mut counts, name, 0)
    entry += amount
}
fn main() {}
"""


class WritableActions(unittest.TestCase):
    def setUp(self):
        entry = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "main.crk"
        entry.touch()
        self.path, self.uri = str(entry), entry.as_uri()
        self.server = Server(io.BytesIO())

    def send(self, method, **params):
        return self.server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": self.uri}, **params}})

    def request(self, source):
        self.send("didOpen", textDocument={"uri": self.uri, "text": source})
        analysis = self.server.analysis(self.path)
        error = next(d for d in analysis.grouped[self.path] if d.code == "E170")
        current = self.server._diagnostic(analysis.line_index(self.path), error, analysis)
        return {"range": current["range"], "context": {"diagnostics": [current], "only": ["quickfix"]}}

    def check_fix(self, source, expected):
        request = self.request(source)
        action, = self.send("codeAction", **request)
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], request["context"]["diagnostics"])
        self.assertEqual(self.server.documents[self.path], source)
        edit, = action["edit"]["changes"][self.uri]
        self.send("didChange", contentChanges=[{"range": edit["range"], "text": edit["newText"]}])
        self.assertEqual(self.server.documents[self.path], expected)
        self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
        self.assertEqual(self.send("codeAction", **request), [])

    def test_map_keeps_existing_try(self):
        self.check_fix(MAP, MAP.replace("mut entry = try", "let entry = mut try"))

    def test_direct_call_keeps_comments_and_unicode(self):
        source = DIRECT.replace("mut count =", 'print("🌿") mut // keep\r\n    count =')
        self.check_fix(source, source.replace("mut //", "let //").replace("= tally", "= mut tally"))

    def test_unhandled_error_and_shared_result_have_no_candidate(self):
        shared = DIRECT.replace("mut Store", "ref Store").replace("mut i64", "ref i64").replace(
            "return mut store.count", "return ref store.count").replace("tally(mut store)", "tally(store)")
        for source in (MAP.replace("try map", "map"), shared):
            with self.subTest(source=source):
                request = self.request(source)
                with patch.object(self.server, "analyse_overlay") as check:
                    self.assertEqual(self.send("codeAction", **request), [])
                    check.assert_not_called()

    def test_bad_followup_use_or_conflicting_borrow_fails_recheck(self):
        for source in (MAP.replace("entry +=", "entry[0] +="),
                       DIRECT.replace("count += 1", "store.count = 3 count += 1")):
            with self.subTest(source=source):
                request = self.request(source)
                self.assertEqual(self.send("codeAction", **request), [])

    def test_unrelated_selection_and_relocated_diagnostic(self):
        request = self.request(DIRECT)
        origin = {"line": 0, "character": 0}
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.send("codeAction", **{**request, "range": {"start": origin, "end": origin}}), [])
            self.send("didChange", contentChanges=[{"text": "// moved\n" + DIRECT}])
            self.assertEqual(self.send("codeAction", **request), [])
            check.assert_not_called()

    def test_stale_ambiguous_and_incomplete(self):
        request = self.request(DIRECT)
        with patch.object(self.server, "analyse_overlay", return_value=None):
            self.assertEqual(self.send("codeAction", **request), [])
        current, = request["context"]["diagnostics"]
        for diagnostics in ([current, current], [{**current, "message": "old"}],
                            [{**current, "data": {"replacement": "let"}}]):
            with self.subTest(diagnostics=diagnostics), patch.object(self.server, "analyse_overlay") as check:
                request["context"]["diagnostics"] = diagnostics
                self.assertEqual(self.send("codeAction", **request), [])
                check.assert_not_called()

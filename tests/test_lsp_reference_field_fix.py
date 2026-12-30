"""Checked ref insertions borrow named storage, including generic record fields."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

import crank
from crank_lang.tooling.lsp_server import Server


SOURCE = """type Pick(comptime T: Type) { item: ref T }
fn main() {
    mut item: i32 = 1
    let choice = Pick(i32) { item: item }
    print(choice.item)
    item = 2
}
"""


class ReferenceFieldFixTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"

    def check(self, source, status=1):
        self.entry.write_text(source)
        output = io.StringIO()
        with redirect_stdout(output):
            result = crank.main(["check", str(self.entry), "--json"])
        self.assertEqual(result, status, output.getvalue())
        self.assertEqual(self.entry.read_text(), source)
        return json.loads(output.getvalue())["issues"]

    def test_exact_insertions_and_rechecked_repairs(self):
        for bad, good in (("item", "item: ref item"), ("item: item", "item: ref item"),
                          ("item: // keep this\n        item", "item: // keep this\n        ref item")):
            with self.subTest(initializer=bad):
                source = SOURCE.replace("item: item", bad)
                issue, = self.check(source)
                self.assertEqual(issue["code"], "E714")
                fix = issue["fix"]
                self.assertEqual(fix["title"], "Borrow field value with ref")
                self.assertEqual((fix["start"], fix["expected"]), (fix["end"], ""))
                repaired = source[:fix["start"]] + fix["replacement"] + source[fix["end"]:]
                self.assertEqual(repaired, SOURCE.replace("item: item", good))
                self.assertEqual(self.check(repaired, status=0), [])

    def test_indexed_member_inserts_before_the_root_and_rejects_stale_requests(self):
        source = """type Pick(comptime T: Type) { item: ref T }
type Row { amount: i32 }
fn main() {
    let rows = [1]Row { Row { amount: 1 } }
    print("🌿") let chosen = Pick(i32) { item: rows[0].amount }
    print(chosen.item)
}
"""
        server = Server(io.BytesIO())
        uri, path = self.entry.as_uri(), str(self.entry)
        self.entry.write_text(source, encoding="utf-8")
        document = {"uri": uri}
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**document, "text": source}}})
        analysis = server.analysis(path)
        issue, = analysis.grouped[path]
        self.assertEqual(issue.code, "E714")
        self.assertEqual(issue.hint, "Write item: ref rows[0].amount.")
        lines = server.lines_of(analysis, path)
        current = server._diagnostic(lines, issue, analysis)
        current["data"] = {"replacement": "other"}
        params = {"textDocument": document, "range": current["range"],
                  "context": {"diagnostics": [current], "only": ["quickfix"]}}
        action, = server.code_actions(params)
        self.assertFalse(action.get("isPreferred"))
        edit, = action["edit"]["changes"][uri]
        start = source.index("rows[")
        self.assertEqual(edit, {"range": server._range(lines, start, start), "newText": "ref "})
        self.assertEqual(server.documents[path], source)
        server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": document, "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
        self.assertFalse(any(server.analysis(path).grouped.values()))
        self.assertEqual(server.code_actions(params), [])

    def test_indexed_place_uses_the_original_expression(self):
        for index, hint in (("0", "Write item: ref items[0]."),
                            ("0 + 1", "Write ref before the place supplied for item.")):
            with self.subTest(index=index):
                source = SOURCE.replace("mut item: i32 = 1", "let items = [2]i32 { 3, 5 }").replace(
                    "item: item", f"item: items[{index}]").replace("    item = 2\n", "")
                issue, = self.check(source)
                self.assertEqual(issue["hint"], hint)
                fix = issue["fix"]
                repaired = source[:fix["start"]] + fix["replacement"] + source[fix["end"]:]
                self.assertEqual(repaired, source.replace("item: items", "item: ref items"))
                self.assertEqual(self.check(repaired, status=0), [])

    def test_slice_diagnostic_and_escaping_borrow_have_no_edit(self):
        slice_view = (Path(__file__).parent / "reject" / "generic-view-array-value.crk").read_text()
        escape = """type Pick(comptime T: Type) { item: ref T }
fn escape() -> Pick(i32) {
    let n: i32 = 1
    return Pick(i32) { item: n }
}
fn main() {}
"""
        for source in (slice_view, escape):
            with self.subTest(source=source):
                issue, = self.check(source)
                self.assertEqual(issue["code"], "E714")
                self.assertNotIn("fix", issue)
        issue, = self.check(escape.replace("item: n", "item: ref n"))
        self.assertEqual(issue["code"], "E713")

    def test_temporaries_and_live_loan_conflicts_have_no_edit(self):
        conflict = SOURCE.replace("    print(choice.item)\n    item = 2", "    item = 2\n    print(choice.item)")
        for source in (SOURCE.replace("item: item", "item: 42"), conflict):
            with self.subTest(source=source):
                issue, = self.check(source)
                self.assertEqual(issue["code"], "E714")
                self.assertNotIn("fix", issue)
        issue, = self.check(conflict.replace("item: item", "item: ref item"))
        self.assertEqual(issue["code"], "E715")

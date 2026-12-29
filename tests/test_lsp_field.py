"""Checked, opt-in field spelling repairs for the current document."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server


SOURCE = "type Row { count: i32 }\nfn read(row: Row) -> i32 { return row.coutn }\nfn main() {}\n"


class FieldActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.path, self.uri = str(self.entry), self.entry.as_uri()
        self.server = Server(io.BytesIO())

    def send(self, method, **params):
        return self.server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": self.uri}, **params}})

    def request(self, source=SOURCE):
        self.entry.write_text(source, encoding="utf-8", newline="")
        self.send("didOpen", textDocument={"uri": self.uri, "text": source})
        analysis = self.server.analysis(self.path)
        issue, = analysis.grouped[self.path]
        self.assertEqual(issue.code, "E107")
        current = self.server._diagnostic(analysis.line_index(self.path), issue, analysis)
        return {"range": current["range"], "context": {"diagnostics": [current], "only": ["quickfix"]}}

    def test_only_the_member_changes_and_the_editor_chooses_when(self):
        source = SOURCE.replace("return", 'print("🌿") return').replace("\n", "\r\n")
        request = self.request(source)
        issue, = request["context"]["diagnostics"]
        self.assertNotIn("data", issue)
        point = issue["range"]["start"]
        request["range"] = {"start": point, "end": point}
        action, = self.send("codeAction", **request)
        self.assertEqual(action["kind"], "quickfix")
        self.assertFalse(action.get("isPreferred"))
        self.assertEqual(action["diagnostics"], [issue])
        self.assertEqual(action["edit"]["changes"], {self.uri: [{"range": issue["range"], "newText": "count"}]})
        self.assertEqual(self.server.documents[self.path], source)
        self.send("didChange", contentChanges=[{"range": issue["range"], "text": "count"}])
        self.assertEqual(self.server.documents[self.path], source.replace("coutn", "count"))
        self.assertFalse(any(self.server.analysis(self.path).grouped.values()))
        self.assertEqual(self.send("codeAction", **request), [])

    def test_ambiguous_spelling_or_unrelated_name_has_no_action(self):
        for source in (SOURCE.replace("count: i32", "count: i32, cout: i32"),
                       SOURCE.replace("coutn", "missing"), SOURCE.replace("row: Row", "row: i32")):
            with self.subTest(source=source):
                request = self.request(source)
                request["context"]["diagnostics"][0]["data"] = {"replacement": "count"}
                with patch.object(self.server, "analyse_overlay") as check:
                    self.assertEqual(self.send("codeAction", **request), [])
                    check.assert_not_called()

    def test_one_missing_extra_or_substituted_letter(self):
        for typo in ("cont", "counnt", "counx"):
            with self.subTest(typo=typo):
                request = self.request(SOURCE.replace("coutn", typo))
                action, = self.send("codeAction", **request)
                self.assertEqual(action["edit"]["changes"][self.uri][0]["newText"], "count")

    def test_similar_but_different_words_are_only_a_hint(self):
        request = self.request(SOURCE.replace("count", "total_bytes").replace("coutn", "total_items"))
        self.assertIn("Did you mean 'total_bytes'?", request["context"]["diagnostics"][0]["message"])
        self.assertEqual(self.send("codeAction", **request), [])

    def test_private_field_from_another_module_is_never_offered(self):
        self.entry.with_name("lib.crk").write_text("module lib\npub type Row { private count: i32 }\n")
        request = self.request(SOURCE.replace("type Row { count: i32 }", "import lib.{Row}"))
        self.assertEqual(self.send("codeAction", **request), [])

    def test_stale_and_off_target_requests_cannot_supply_the_edit(self):
        request = self.request()
        current = request["context"]["diagnostics"][0]
        current["data"] = {"replacement": "other"}
        cursor = {"line": 0, "character": 0}
        off = {"start": cursor, "end": cursor}
        with patch.object(self.server, "analyse_overlay") as check:
            self.assertEqual(self.send("codeAction", **{**request, "range": off}), [])
            self.send("didChange", contentChanges=[{"text": SOURCE.replace("coutn", "counx")}])
            self.assertEqual(self.send("codeAction", **request), [])
            check.assert_not_called()

    def test_import_must_still_have_the_same_unique_spelling(self):
        library = self.entry.with_name("lib.crk")
        library.write_text("module lib\npub type Row { count: i32 }\n")
        request = self.request(SOURCE.replace("type Row { count: i32 }", "import lib.{Row}"))
        request["context"]["diagnostics"][0]["data"] = {"replacement": "untrusted"}
        action, = self.send("codeAction", **request)
        self.assertEqual(action["edit"]["changes"][self.uri][0]["newText"], "count")
        library.write_text("module lib\npub type Row { count: i32, cout: i32 }\n")
        self.assertEqual(self.send("codeAction", **request), [])

    def test_correcting_an_assignment_cannot_introduce_a_loan_conflict(self):
        source = """type Row { count: i32 }
type Pick { item: ref i32 }
fn main() {
    mut row = Row { count: 1 }
    let saved = Pick { item: ref row.count }
    row.coutn = 2
    print(saved.item)
}
"""
        request = self.request(source)
        candidate = source.replace("row.coutn", "row.count")
        checked = self.server.analyse_overlay(self.path, {self.path: candidate})
        self.assertEqual([d.code for d in checked.grouped[self.path]], ["E715"])
        self.assertEqual(self.send("codeAction", **request), [])

    def test_repair_that_would_fail_type_or_ownership_checks_is_withheld(self):
        for source in (SOURCE.replace("count: i32", "count: bool"),
                       SOURCE.replace("return row.coutn", "row.coutn = 2 return 0")):
            with self.subTest(source=source):
                request = self.request(source)
                self.assertEqual(self.send("codeAction", **request), [])
                self.assertEqual(self.server.documents[self.path], source)

"""Checked quick fixes against the open module graph."""

import io
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.lsp_server import Server


class MatchActions(unittest.TestCase):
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

    def actions(self, diagnostics, only=None, selection=None):
        return self.server.handle({"method": "textDocument/codeAction", "params": {
            "textDocument": {"uri": self.entry.as_uri()}, "range": selection,
            "context": {"diagnostics": diagnostics, "only": only}}})

    def apply(self):
        diagnostics = self.diagnostics()
        self.assertIn("E192", [d["code"] for d in diagnostics])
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

    def test_dispatcher_rechecks_ownership_for_imports_too(self):
        self.open(self.entry, "fn f() -> io.Error!void {}")
        action, = self.actions(self.diagnostics())
        self.assertEqual(action["title"], 'import "core:io"')
        self.open(self.entry, 'import "base:cleanup"\ntype File { bytes: Buffer(u8) }\n'
                              'impl cleanup.MustConsume for File {}\nfn f(file: File) -> io.Error!void {}')
        diagnostics = self.diagnostics()
        self.assertIn("E294", [d["code"] for d in diagnostics])
        self.assertEqual(self.actions(diagnostics), [])

    def test_imported_unsaved_variants_preserve_existing_arms_and_payloads(self):
        other = self.entry.with_name("shapes.crk")
        other.write_text("pub enum Shape { Dot, Line }\n")
        source = ("import shapes.{Shape}\r\nfn draw(payload: Shape) {\r\n"
                  "    match payload {\r\n        Shape.Dot, Shape.Line { print(\"}\") } // }\r\n    }\r\n}\r\n")
        self.open(self.entry, source)
        self.assertEqual(self.diagnostics(), [])
        self.open(other, "pub enum Shape { Dot, Rect { w: i32, h: i32 }, Line, Blank }\n")
        addition = self.apply()
        self.assertEqual(addition, "        Shape.Rect(payload1) { assert(false) }\r\n"
                                   "        Shape.Blank { assert(false) }\r\n")
        self.assertEqual(self.server.documents[str(self.entry)], source.replace("    }\r\n", addition + "    }\r\n"))
        self.assertNotIn("Rect", other.read_text())

    def test_generic_inline_borrowed_match_utf16(self):
        self.open(self.entry, 'enum Slot(comptime T: Type) { Empty, Full(T) }\n'
                              'fn visit(s: Slot(i32)) { print("🌐") match borrow s { Slot.Empty {} } }')
        self.assertIn("Slot.Full(payload) { assert(false) }", self.apply())

    def test_empty_match(self):
        self.open(self.entry, "enum Op { Add, Sub } fn run(op: Op) { match op {} }")
        self.assertIn("Op.Sub { assert(false) }", self.apply())

    def test_declines_stale_or_unrelated_requests(self):
        self.open(self.entry, "enum E { A, B } fn f(e: E) { match e { E.A {} } }")
        d, = self.diagnostics()
        self.assertEqual(self.actions([d], ["refactor"]), [])
        self.assertEqual(self.actions([{**d, "message": "missing C"}]), [])
        self.assertEqual(self.actions([{**d, "source": "other"}]), [])
        self.assertEqual(self.actions([{**d, "range": {}}]), [])

    def test_declines_invented_return_and_unconsumed_payload(self):
        for source in (
            "enum E { A, B } fn f(e: E) -> i32 { match e { E.A { return 1 } } }",
            'import "base:cleanup"\ntype File { bytes: Buffer(u8) }\nimpl cleanup.MustConsume for File {}\n'
            'enum E { A, B(File) } fn f(e: E) { match move e { E.A {} } }',
        ):
            with self.subTest(source=source):
                self.open(self.entry, source)
                diagnostics = self.diagnostics()
                self.assertIn("E192", [d["code"] for d in diagnostics])
                self.assertEqual(self.actions(diagnostics), [])

    def test_text_gets_its_wildcard_arm(self):
        for source, wanted in (
                ('fn f(t: str) {\r\n    match t {\r\n        "}", "a" { print("🌐") }\r\n    }\r\n}\r\n', "        _ { assert(false) }\r\n"),
                ('fn f(t: []u8) { match t { "a" {} "b" {} } }', "\n    _ { assert(false) }\n")):
            with self.subTest(source=source):
                self.open(self.entry, source)
                diagnostics = self.diagnostics()
                self.assertEqual([d["code"] for d in diagnostics], ["E702"])
                action, = self.actions(diagnostics)
                uri = self.entry.as_uri()
                edit, = action["edit"]["changes"][uri]
                self.assertEqual(edit["newText"], wanted)
                self.server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": uri}, "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
                self.assertEqual(self.diagnostics(), [])
        # A match on numbers may cover its type without one.
        self.open(self.entry, "fn f(n: i32) { match n { 1 {} } }")
        self.assertEqual([d["code"] for d in self.diagnostics()], ["E702"])
        self.assertEqual(self.actions(self.diagnostics()), [])

    def test_a_rename_reaches_the_matched_name_and_no_arm(self):
        for ty, arms in (("[]u8", '"-t" { return 1 } "t" { return 2 } "tt" { return t.len as i32 }'),
                         ("str", '"-t", "t" { return 1 }'), ("i32", "1 { return 1 } 2 { return t }")):
            with self.subTest(ty):
                source = f"fn f(t: {ty}) -> i32 {{\n    match t {{ {arms} _ {{ return 0 }} }}\n}}\n"
                self.open(self.entry, source)
                self.assertEqual(self.diagnostics(), [])
                uri = self.entry.as_uri()
                changes = self.server.handle({"method": "textDocument/rename", "params": {
                    "textDocument": {"uri": uri}, "position": {"line": 0, "character": 5}, "newName": "word"}})["changes"][uri]
                places = {(e["range"]["start"]["line"], e["range"]["start"]["character"]) for e in changes}
                line = source.split("\n")[1]
                wanted = {(0, 5), (1, 10)} | {(1, line.index(read) + 7) for read in ("return t.len", "return t }") if read in line}
                self.assertEqual(places, wanted)

    def test_declines_synthetic_inner_match(self):
        self.open(self.entry, "enum Op { A, B } enum Token { Op(Op) } "
                              "fn f(t: Token) { match t { Token.Op(Op.A) {} } }")
        diagnostics = self.diagnostics()
        self.assertIn("E192", [d["code"] for d in diagnostics])
        self.assertEqual(self.actions(diagnostics), [])

    def test_text_operand_borrows_a_named_place_in_the_open_document(self):
        for declarations, parameter, place, call in (
                ("", "b: [2]u8", "b", "view"),
                ("", "b: ref Buffer(u8)", "b", "view"),
                ("type Row { name: Buffer(u8) }\n", "r: ref Row", "r.name", "view"),
                ('import "core:text" as words\n', "t: ref words.Text", "t", "words.as_bytes")):
            with self.subTest(parameter=parameter):
                source = declarations + f'fn f({parameter}) {{ print("🌐") match {place} {{ "ok" {{}} _ {{}} }} }}\r\n'
                self.open(self.entry, source)
                diagnostic, = self.diagnostics()
                self.assertEqual(diagnostic["code"], "E704")
                action, = self.actions([diagnostic], selection=diagnostic["range"])
                self.assertEqual(action["title"], f"Match bytes with {call}")
                self.assertFalse(action.get("isPreferred"))
                self.assertEqual(action["diagnostics"], [diagnostic])
                uri = self.entry.as_uri()
                edit, = action["edit"]["changes"][uri]
                expected = source.replace(f"match {place}", f"match {call}({place})")
                self.assertEqual(self.server.documents[str(self.entry)], source)
                self.server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": uri}, "contentChanges": [{"range": edit["range"], "text": edit["newText"]}]}})
                self.assertEqual(self.server.documents[str(self.entry)], expected)
                self.assertEqual(self.diagnostics(), [])
                self.assertEqual(self.actions([diagnostic]), [])

    def test_text_operand_refuses_ambiguous_stale_or_unverified_edits(self):
        from unittest.mock import patch

        for source in ('fn f(b: Buffer(u8)) { match move b { "ok" {} _ {} } }',
                       'fn f(x: f64) { match x { 1 {} _ {} } }',
                       'fn f(b: [2]u8) { match b { "ok" {} _ {} } match b { "x" {} _ {} } }'):
            with self.subTest(source=source):
                self.open(self.entry, source)
                diagnostics = self.diagnostics()
                self.assertIn("E704", [d["code"] for d in diagnostics])
                with patch.object(self.server, "analyse_overlay") as check:
                    self.assertEqual(self.actions(diagnostics), [])
                    check.assert_not_called()

        self.open(self.entry, 'fn f(b: [2]u8) { match b { "ok" {} _ {} } }')
        diagnostic, = self.diagnostics()
        with patch.object(self.server, "analyse_overlay", return_value=None) as check:
            point = {"line": 0, "character": 0}
            self.assertEqual(self.actions([diagnostic], selection={"start": point, "end": point}), [])
            self.assertEqual(self.actions([{**diagnostic, "message": "stale"}]), [])
            check.assert_not_called()
            self.assertEqual(self.actions([diagnostic]), [])
            check.assert_called_once()

    def test_text_operand_rechecks_the_previously_unchecked_arms(self):
        self.open(self.entry, 'fn f(b: [2]u8) { match b { "ok" { print(unknown) } _ {} } }')
        diagnostic, = self.diagnostics()
        self.assertEqual(diagnostic["code"], "E704")
        self.assertEqual(self.actions([diagnostic]), [])

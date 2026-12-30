"""Checked repairs for value.method() with a single visible qualified candidate."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import crank
from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import Server


ADD = """trait Add { fn add(self: mut Self, n: i32) }
impl Add for i32 { fn add(self: mut Self, n: i32) { self += n } }
fn main() { mut x: i32 = 1 x.add(2) print(x) }
"""


class ReceiverFixes(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.entry = Path(root.name).resolve() / "main.crk"

    def modules(self, **modules):
        root = self.entry.parent
        (root / "crank.toml").write_text('[collections]\nlib = "lib"\n')
        (root / "lib").mkdir()
        for name, text in modules.items():
            (root / f"lib/{name}.crk").write_text(text)
        self.assertEqual(lock_command(root, out=lambda _: None), 0)

    def check(self, source, *args, status=1):
        self.entry.write_text(source)
        output = io.StringIO()
        with redirect_stdout(output):
            code = crank.main(["check", str(self.entry), "--json", *args])
        self.assertEqual(code, status, output.getvalue())
        self.assertEqual(self.entry.read_text(), source)
        return json.loads(output.getvalue())["issues"]

    def test_trait_mutation_preserves_other_arguments_and_comments(self):
        text = ADD.replace("x.add(2)", "x.add(// keep\n 2)")
        issue, = self.check(text)
        self.assertEqual(issue["code"], "E228")
        self.assertEqual(issue["hint"], "Write Add.add(mut x, ...).")
        self.assertEqual([issue], self.check(text, "--cache", "on"))
        fix = issue["fix"]
        edited = text[:fix["start"]] + fix["replacement"] + text[fix["end"]:]
        self.assertEqual(edited, text.replace("x.add(", "Add.add(mut x, "))
        self.assertEqual(self.check(edited, status=0), [])

    def test_selected_trait_borrows_without_mut(self):
        self.entry.with_name("reader.crk").write_text(
            "pub trait Read { fn read(self: ref Self) -> i32 }\n"
            "impl Read for i32 { fn read(self: ref Self) -> i32 { return self } }\n")
        source = "import reader.{Read}\nfn main() { let x: i32 = 1 print(x.read()) }"
        issue, = self.check(source)
        self.assertEqual(issue["fix"]["replacement"], "Read.read(x")

    def test_qualified_module_uses_alias_and_parameter_mode(self):
        self.modules(ops="pub fn bump(n: mut i32) { n += 1 }\npub fn read(n: ref i32) -> i32 { return n }")
        for call, replacement in (("x.bump()", "chosen.bump(mut x"), ("print(x.read())", "chosen.read(x")):
            source = 'import "lib:ops" as chosen\nfn main() { mut x: i32 = 1 ' + call + ' }'
            issue, = self.check(source)
            self.assertEqual(issue["code"], "E295")
            self.assertEqual(issue["fix"]["replacement"], replacement)
            self.assertEqual(self.check(source, "--cache", "on"), [issue])

    def test_ambiguous_trait_or_module_no_edit(self):
        self.modules(one="pub fn bump(x: mut i32) { x += 1 }", two="pub fn bump(x: mut i32) { x += 2 }")
        for source in ("trait More { fn add(self: mut Self, n: i32) }\n" + ADD,
                       'import "lib:one"\nimport "lib:two"\nfn main() { mut x = 1 x.bump() }'):
            issue, = self.check(source)
            self.assertIn(issue["code"], ("E228", "E295"))
            self.assertNotIn("fix", issue)

    def test_no_edit_if_recheck_fails_or_prefix_has_trivia(self):
        for source in (ADD.replace("mut x:", "let x:"), ADD.replace("x.add(", "x. // preserve\n add("),
                       ADD.replace("x.add(2)", "x.add(true)")):
            issue, = self.check(source)
            self.assertEqual(issue["code"], "E228")
            self.assertNotIn("fix", issue)
        with patch.object(Server, "analyse_overlay", return_value=None):
            self.assertNotIn("fix", self.check(ADD)[0])

    def test_editor_ignores_client_replacement_and_stale_diagnostic(self):
        path, uri = str(self.entry), self.entry.as_uri()
        self.entry.write_text(ADD)
        server = Server(io.BytesIO())
        server.documents[path] = ADD
        analysis = server.analyse(path)
        diagnostic, = analysis.grouped[path]
        item = server._diagnostic(analysis.line_index(path), diagnostic, analysis)
        item["data"] = {"replacement": "wrong"}
        params = {"textDocument": {"uri": uri}, "range": item["range"],
                  "context": {"diagnostics": [item], "only": ["quickfix"]}}
        action, = server.code_actions(params)
        edit, = action["edit"]["changes"][uri]
        self.assertEqual(edit["newText"], "Add.add(mut x, ")
        item["message"] = "stale"
        self.assertEqual(server.code_actions(params), [])
        self.assertEqual(server.documents[path], ADD)

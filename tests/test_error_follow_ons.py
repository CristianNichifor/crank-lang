"""One mistake gives one error, and every independent mistake is still reported."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.tooling.lsp_server import Server
from crank_lang.tooling.source_formatter import format_file

ROOT = Path(__file__).resolve().parents[1]


def found(source):
    return [(d.code, d.token.line) for d in compile_source(source)[3]]


class FailedDeclarationTests(unittest.TestCase):
    def test_uses_of_a_failed_declaration_are_silent(self):
        for name, declaration, uses in (
                ("let", "let a = missing()", "print(a)\n let b = a + 1\n print(b)\n if a > 2 { print(a) }"),
                ("mut", "mut a = missing()", "a += 1\n a = 3\n for i in 0..a { print(i) }\n while a < 3 { a += 1 }"),
                ("duplicate", "let a = 1 let a = true", "if a { print(1) }"),
                ("written type differs", "let n: i32 = true", "if n { print(n) }"),
                ("destructure", "let Pair { a, b } = missing()", "print(a, b)\n let c = a.x[b]\n print(c)"),
                ("catch", "let a = missing() catch |e| { return }", "print(a)"),
                ("match", "let a = missing()", "match a { Shape.Dot(size) { print(size) } _ { print(a) } }\n"
                                                 "match a { 1 { print(1) } _ { print(2) } }")):
            with self.subTest(name):
                self.assertEqual(len(found(f"type Pair {{ a: i32, b: i32 }}\nenum Shape {{ Dot(i32), None }}\nfn main() {{\n{declaration}\n{uses}\n}}")), 1)

    def test_a_written_type_checks_the_uses(self):
        self.assertEqual(found("fn main() {\n let a: i32 = missing()\n print(a + 1)\n let b: bool = a\n a = 2\n}"),
                         [("E101", 2), ("E103", 4), ("E110", 5)])

    def test_the_wrong_value_of_a_task_handle_is_the_error(self):
        source = ("error Error { include task.Error }\nfn double(n: i64) -> i64 { return n * 2 }\n"
                  "fn work(HEAD) -> Error!void {\n try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {\n"
                  "  let h = VALUE\n  print(try task.join(move h))\n }\n}\n")
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder).resolve() / "main.crk"
            for head, value, places in (
                    ("", "missing(1)", [("E101", 5)]), ("", "try missing(1)", [("E101", 5)]), ("", "try spawn double(1)", [("E101", 5)]),
                    ("", "double(1)", [("E303", 6)]),  # nothing is wrong with the value: it is no task
                    ("comptime T: Type, x: T", "double(1)", [("E303", 6)]),  # no instance, so the body is not checked
                    ("", "try spawn tasks, double(1)", [])):
                with self.subTest(head=head, value=value):
                    entry.write_text(source.replace("HEAD", head).replace("VALUE", value))
                    _, _, diagnostics, _ = compile_path(entry)
                    self.assertEqual([(d.code, d.token.line) for d in diagnostics], places)

    def test_independent_errors_stay(self):
        self.assertEqual(found("fn main() {\n let a = missing()\n if a > 1 {\n  print(other)\n } else {\n  print(third)\n }\n"
                               " for i in 0..a {\n  print(fourth)\n }\n while a {\n  print(fifth)\n }\n print(sixth)\n}\n"
                               "fn next() { print(a) }"),
                         [("E101", line) for line in (2, 4, 6, 9, 12, 14, 16)])

    def test_unsafe_is_not_called_needless_over_a_failed_statement(self):
        _, _, checker, diagnostics = compile_source("fn main() {\n let p = missing()\n unsafe { print(p) }\n}")
        self.assertEqual((len(diagnostics), checker.warnings), (1, []))

    def test_a_follow_on_is_never_the_only_error(self):
        """Without the error that explains it, a follow-on is reported like any other."""
        from crank_lang.frontend import closures
        from crank_lang.frontend.frontend import FailedBinding
        _, parser, checker, _ = compile_source("fn main() { }")
        with self.assertRaises(Fault) as caught: FailedBinding("a", parser.tokens[0]).ty
        for _ in range(2): closures.report(checker, caught.exception.diagnostic)
        self.assertEqual([d.code for d in checker.diagnostics], ["E101"])
        with self.assertRaises(Fault): lower(compile_source("fn main() { let a = missing() print(a) }")[2])


class ShadowingTests(unittest.TestCase):
    SOURCE = ('import "core:text"\nimport other.{twice}\nfn node(x: i32) -> i32 { return x }\n'
              "fn first(node: i32) -> i32 { return node }\n"
              "fn main() {\n let node = 1\n for twice in 0..3 { }\n let text = 2\n let fine = 3\n}\n")

    def test_one_run_reports_every_shadowing_local_alike_everywhere(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder).resolve() / "main.crk"
            entry.write_text(self.SOURCE)
            (entry.parent / "other.crk").write_text("\npub fn twice(x: i32) -> i32 { return x * 2 }\n")
            with self.assertRaises(Fault) as caught: compile_path(entry)
            diagnostics = caught.exception.diagnostics
            self.assertEqual([(d.code, d.token.line) for d in diagnostics], [("E205", 4), ("E205", 6), ("E205", 7), ("E293", 8)])
            declared = [(Path(at.file).name, at.line) for d in diagnostics for _, at in d.notes]
            self.assertEqual(declared, [("main.crk", 3), ("main.crk", 3), ("other.crk", 2), ("main.crk", 1)])
            places = [(d.code, d.token.line, d.token.col) for d in diagnostics]
            for options in ([], ["--cache", "on"]):
                shown = subprocess.run([sys.executable, str(ROOT / "crank"), "check", "--json", *options, str(entry)],
                                       capture_output=True, text=True, timeout=60)
                issues = json.loads(shown.stdout)["issues"]
                self.assertEqual([(i["code"], i["line"], i["column"]) for i in issues], places)
                note, = issues[-1]["notes"]
                self.assertEqual((note["file"], note["line"], note["message"]), (str(entry), 1, "text is imported here"))
            analysis = Server(io.BytesIO()).analyse(str(entry))
            self.assertEqual([(d.code, d.token.line, d.token.col) for d in analysis.grouped[str(entry)]], places)


class HintTests(unittest.TestCase):
    def test_a_narrower_error_set_names_return_try(self):
        source = ("error Small { A }\nerror Wide { include Small, B }\nfn narrow() -> Small!i32 { return 1 }\n"
                  "fn wide() -> Wide!i32 { return narrow() }\n")
        diagnostic, = compile_source(source)[3]
        self.assertEqual(diagnostic.code, "E103")
        self.assertIn("return try narrow(", diagnostic.hint)
        self.assertEqual(found(source.replace("return narrow()", "return try narrow()")), [])
        back = "fn back() -> Small!i32 { return wide() }\n"  # try is E311 here, so the hint does not name it
        self.assertNotIn("return try", compile_source(source.replace("return narrow()", "return try narrow()") + back)[3][0].hint)

    def test_the_view_that_the_help_names_works(self):
        for value in ("view(o.held)", "o.cells[0..]", "o.cells[1..n]", "view(o.rows[n])", "view(a)"):
            source = ("type Code { text: []u8 }\ntype Owner { held: Buffer(u8), cells: [4]u8, rows: [2][4]u8 }\n"
                      "fn size(c: Code) -> usize { return c.text.len }\n"
                      "fn go(o: ref Owner, a: [4]u8, n: usize) -> usize { return size(Code { text: %s }) }\n" % value)
            with self.subTest(value):
                diagnostic, = compile_source(source)[3]
                self.assertEqual(diagnostic.code, "E714")
                line = diagnostic.hint.partition(": ")[2].partition(". Then")[0]
                self.assertEqual(line, f"let text = {value}")
                self.assertEqual(found(source.replace("return size(Code { text: %s })" % value, line + " return size(Code { text })")), [])

    def test_fmt_names_a_file_that_is_not_utf_8(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.crk"
            path.write_bytes(b"fn main() {\n  // \xff\n}\n")
            said = io.StringIO()
            with contextlib.redirect_stderr(said): self.assertEqual(format_file(path), 1)
            self.assertIn(f"{path}:2:6: error[E001]", said.getvalue())
            self.assertEqual(path.read_bytes(), b"fn main() {\n  // \xff\n}\n")


if __name__ == "__main__":
    unittest.main()

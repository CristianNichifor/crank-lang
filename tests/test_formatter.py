"""Formatter contracts over every .crk file: only whitespace changes, idempotence, equal IR."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crank_lang.frontend.frontend import Fault, compile_source  # noqa: E402
from crank_lang.frontend import frontend  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.tooling.source_formatter import format_source, significant  # noqa: E402

POSITIONS = {"line", "column", "col", "start", "end"}


def _strip(value):
    # Source positions move with whitespace; everything else must not.
    if isinstance(value, dict): return {k: _strip(v) for k, v in value.items() if k not in POSITIONS}
    if isinstance(value, list): return [_strip(v) for v in value]
    return value


def _meaning(source):
    try:
        _, _, checker, diagnostics = compile_source(source)
        if diagnostics: return ("diagnostics", [d.code for d in diagnostics])
        return ("ir", json.dumps(_strip(lower(checker).dump()), sort_keys=True, default=str))
    except Fault as e:
        return ("fault", e.diagnostic.code)


class FormatterTests(unittest.TestCase):
    def test_mixed_newlines_keep_code_outside_comments(self):
        src = "// ordinary\r/// [main]\r\nfn main(){}\n"
        self.assertEqual(format_source(src), "// ordinary\n/// [main]\nfn main() {}\n")

    def test_plan_example(self):
        self.assertEqual(format_source("fn add(a:i32,b:i32)->i32{\n  return a+b   // sum\n}\n\n\n\nfn main() {\nprint(add(1,2))   \n}"),
                         "fn add(a: i32, b: i32) -> i32 {\n    return a + b // sum\n}\n\nfn main() {\n    print(add(1, 2))\n}\n")

    def test_catch_binding_bars_hug_the_name(self):
        self.assertEqual(format_source("fn f()->i32{\nlet x = g() catch| e |{return 1|2}\nreturn g() catch   |e|-1\n}"),
                         "fn f() -> i32 {\n    let x = g() catch |e| {return 1 | 2}\n    return g() catch |e| -1\n}\n")

    def test_bitwise_or_after_a_field_named_catch(self):
        src = "type Flags{catch:u32}\nfn bits(f:Flags,b:u32,c:u32)->u32{return f.catch|b|c}\n"
        expected = "type Flags {catch: u32}\nfn bits(f: Flags, b: u32, c: u32) -> u32 {return f.catch | b | c}\n"
        self.assertEqual(format_source(src), expected)
        self.assertEqual(format_source(expected), expected)
        self.assertEqual(_meaning(src), _meaning(expected))

    def test_closers_dedent_and_blank_lines_collapse(self):
        src = "\n\nfn main() {\n  if true {\n  print(1)\n      }\n\n\n  print(2)\n}\n\n"
        self.assertEqual(format_source(src), "fn main() {\n    if true {\n        print(1)\n    }\n\n    print(2)\n}\n")

    def test_closure_literal_without_captures_is_spaced(self):
        source = "fn f(g: ref fn(i32)) { g(1) }\nfn main() { f(fn(a){ print(a) }) f(fn  [](a) { print(a) }) }\n"
        self.assertEqual(format_source(source),
                         "fn f(g: ref fn(i32)) { g(1) }\nfn main() { f(fn (a) { print(a) }) f(fn [](a) { print(a) }) }\n")

    def test_operator_spacing_follows_the_syntax_tree(self):
        src = "fn f(a: i32, b: i32) -> i32 {\n    let c = a-  -b*2\n    let d = - c\n    if !(d<0)and a>=b { return -(a%b) }\n    return c<<1\n}\n"
        self.assertEqual(format_source(src), "fn f(a: i32, b: i32) -> i32 {\n    let c = a - -b * 2\n    let d = -c\n"
                         "    if !(d < 0) and a >= b { return -(a % b) }\n    return c << 1\n}\n")

    def test_operators_in_constants_and_array_lengths_are_spaced(self):
        # The parser folds these away, so they are not in the syntax tree.
        src = "const A: i32 = - 4+2*  3\nconst B: [A+1]u8 = [A+1]u8 { repeat 1 }\nfn f(comptime N: usize, a: [2*N+1]u8, g: ref fn([N-1]u8)) -> [N+1]u8 { return a }\n"
        self.assertEqual(format_source(src), "const A: i32 = -4 + 2 * 3\nconst B: [A + 1]u8 = [A + 1]u8 { repeat 1 }\n"
                         "fn f(comptime N: usize, a: [2 * N + 1]u8, g: ref fn([N - 1]u8)) -> [N + 1]u8 { return a }\n")

    def test_blanks_after_a_comment_go_but_documentation_keeps_them(self):
        src = "// a \t \n/// b  \nfn f() { let s = \"// c  \" //  \n}\n"
        self.assertEqual(format_source(src), "// a\n/// b  \nfn f() { let s = \"// c  \" //\n}\n")
        self.assertEqual(format_source(src.replace("\n", "\r\n")), format_source(src).replace("\n", "\r\n"))

    def test_match_range_arms_stay_tight(self):
        src = "fn f(x: i32) -> i32 {\n    match x {\n        -9 ..= -1 { return 1 }\n        0..=9 { return 2 }\n        _ { return 3 }\n    }\n}\n"
        self.assertEqual(format_source(src), "fn f(x: i32) -> i32 {\n    match x {\n        -9..=-1 { return 1 }\n"
                         "        0..=9 { return 2 }\n        _ { return 3 }\n    }\n}\n")

    def test_import_list_follows_the_dot(self):
        self.assertEqual(format_source("import core.map. {Map,new}\nfn main() { return }\n"),
                         "import core.map.{Map, new}\nfn main() { return }\n")

    def test_syntax_errors_are_left_alone(self):
        self.assertIsNone(format_source("fn main( {"))
        self.assertIsNone(format_source("fn main() { $ }"))

    def test_scoped_writable_result_does_not_mark_a_readonly_reference(self):
        program = frontend.Parser("fn main() {}").program()
        checker = frontend.Checker(program)
        checker.current = program.children[0]
        reference = frontend.Ty("ref", frontend.Ty("i32"))
        token = program.token
        def name(value): return frontend.Node("name", token, value)

        # Model reuse of one Binding address after a scope ends, independently
        # of which addresses the Python allocator happens to hand out.
        def binding_id(value): return 1 if isinstance(value, frontend.Binding) else id(value)
        with mock.patch.object(frontend, "id", binding_id, create=True):
            checker.scopes.append({})
            bind = frontend.Node("bind", token, "writable", [name("result")],
                                 {"type": None, "mutable": False, "writable_result": True})
            with mock.patch.object(checker, "expr", return_value=reference):
                checker.stmt(bind)
            writable = name("writable")
            self.assertEqual(checker.expr(writable), reference.elem)
            self.assertTrue(writable.attrs.get("alias_mut"))
            checker.scopes.pop()

            checker.scopes.append({"readonly": frontend.Binding(reference, False)})
            readonly = name("readonly")
            self.assertFalse(checker.writable_result(readonly))
            self.assertEqual(checker.expr(readonly), reference)
            self.assertNotIn("alias_mut", readonly.attrs)
            self.assertNotIn("mut_through", readonly.attrs)

    def test_mutable_iteration_followed_by_readonly_iteration_keeps_ir(self):
        source = (ROOT / "tests/pass/iteration-map-mut.crk").read_text()
        formatted = format_source(source)
        self.assertIsNotNone(formatted)
        expected = _meaning(source)
        self.assertEqual(expected[0], "ir")
        self.assertEqual(_meaning(formatted), expected)

    # Keep each batch below the Windows worker's traceback timer. Interleave
    # paths so large examples and rejection fixtures are spread across tests.
    def test_repository_contracts_batch_1(self):
        self.check_repository_sources(0)

    def test_repository_contracts_batch_2(self):
        self.check_repository_sources(1)

    def test_repository_contracts_batch_3(self):
        self.check_repository_sources(2)

    def test_repository_contracts_batch_4(self):
        self.check_repository_sources(3)

    def check_repository_sources(self, batch):
        files = subprocess.run(["git", "ls-files", "-z", "*.crk"], cwd=ROOT, capture_output=True,
                               text=True, check=True).stdout.removesuffix("\0").split("\0")
        self.assertGreater(len(files), 300)
        formatted_count = 0
        for name in files[batch::4]:
            source = (ROOT / name).read_text()
            out = format_source(source)
            if out is None: continue
            formatted_count += 1
            with self.subTest(file=name):
                self.assertEqual(format_source(out), out)
                self.assertEqual(significant(out), significant(source))
                # The same text has the same meaning: only a file that the formatter changes is compiled.
                if out != source: self.assertEqual(_meaning(out), _meaning(source))
        self.assertGreater(formatted_count, 380 // 4)

    def test_cli_check_and_write_on_a_copy(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a.crk"
            path.write_text("fn main() {\nprint(1,)\n}\n")
            run = lambda *a: subprocess.run([sys.executable, str(ROOT / "crank"), "fmt", *a, str(path)], capture_output=True, text=True)
            self.assertEqual(run("--check").returncode, 1)
            self.assertEqual(run().returncode, 0)
            self.assertEqual(path.read_text(), "fn main() {\n    print(1,)\n}\n")
            self.assertEqual(run("--check").returncode, 0)
            path.write_text("fn main( {\n")
            self.assertEqual(run().returncode, 1)
            self.assertEqual(run("--check", "--skip-invalid").returncode, 0)
            self.assertEqual(path.read_text(), "fn main( {\n")


if __name__ == "__main__":
    unittest.main()

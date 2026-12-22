"""Wildcard, literal, range, nested and several-variant match arms agree on all four backends."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import compile_source

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ("match-wildcard-literals.crk", "match-wildcard-owner.crk", "match-nested.crk", "match-deep.crk",
            "match-omitted-arguments.crk", "match-several-variants.crk")
REJECTS = {
    "match-wildcard-not-last.crk": "E700", "match-wildcard-duplicate.crk": "E700",
    "match-literal-overlap.crk": "E701", "match-literal-type.crk": "E701",
    "match-literal-out-of-range.crk": "E701", "match-literal-non-exhaustive.crk": "E702",
    "match-bool-non-exhaustive.crk": "E702", "match-string-scrutinee.crk": "E704",
    "match-float-scrutinee.crk": "E704", "match-deep-missing.crk": "E192",
    "match-nested-non-exhaustive.crk": "E192",
    "match-omitted-arguments-enum.crk": "E190", "match-omitted-arguments-variant.crk": "E190",
    "match-omitted-arguments-payload.crk": "E103",
    "match-several-variants-payload.crk": "E190", "match-several-variants-binding.crk": "E190",
    "match-several-variants-other-enum.crk": "E190", "match-several-variants-duplicate.crk": "E191",
    "match-several-variants-non-exhaustive.crk": "E192", "match-wildcard-unreachable.crk": "E700",
    "match-literal-wildcard-unreachable.crk": "E700", "match-several-literals-overlap.crk": "E701",
}


def run(*args):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=120, cwd=ROOT)


class MatchPatternTests(unittest.TestCase):
    def test_reject_fixtures_report_their_code(self):
        for name, code in REJECTS.items():
            with self.subTest(name):
                diagnostics = compile_source((ROOT / "tests/reject" / name).read_text())[3]
                self.assertEqual([d.code for d in diagnostics][:1], [code])

    def test_missing_nested_arm_reports_path(self):
        diagnostic = compile_source((ROOT / "tests/reject/match-deep-missing.crk").read_text())[3][0]
        self.assertIn("inside Item / Operator for Op; missing Add", diagnostic.message)

    def test_nested_patterns_keep_duplicate_coverage_and_move_checks(self):
        header = ("enum Leaf { Pair { x: Buffer(u8), y: i32 }, End }\n"
                  "enum Row { Data(Leaf) }\nenum Page { Entry(Row) }\n"
                  "fn sink(b: Buffer(u8)) {}\n")
        pair = "Page.Entry(Row.Data(Leaf.Pair { x, y })) {} "
        end = "Page.Entry(Row.Data(Leaf.End)) {} "
        for arms, expected in (
                (pair + end + end, "E191"),
                (pair + end + "_ {}", "E700"),
                (pair.replace("x, y", "x, y: x") + end, "E104"),
                (pair.replace("{}", "{ sink(move x) }") + end, "E160"),
                (pair + end + "Page.Entry(Row.Data(all)) {}", "E191")):
            with self.subTest(arms=arms):
                source = header + "fn check(p: ref Page) { match borrow p { " + arms + " } }\nfn main() {}\n"
                self.assertEqual([d.code for d in compile_source(source)[3]][:1], [expected])

    def test_consumed_nested_field_cannot_move_twice(self):
        result = run(sys.executable, "crank", "check", ROOT / "tests/reject/match-deep-moved.crk")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E160", result.stdout + result.stderr)
        self.assertIn("already moved", result.stdout + result.stderr)

    def test_nested_explicit_and_inferred_enum_arguments(self):
        source = ("enum Box(comptime T: Type) { Put(T) }\nenum Leaf { Num(i32) }\n"
                  "fn check(v: Box(Box(Leaf))) -> i32 {\n"
                  "    match v { Box.Put(Box(Leaf).Put(Leaf.Num(n))) { return n } }\n"
                  "}\nfn main() {}\n")
        self.assertEqual(compile_source(source)[3], [])

    def test_covering_literal_match_leaves_the_last_arm_untested(self):
        source = "fn pick(flag: bool) -> i32 { match flag { true { return 1 } false { return 2 } } }\nfn main() {}\n"
        ast, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        scope = ast.children[0].children[0] if ast.children[0].kind == "fn" else None
        self.assertIsNotNone(scope)
        chain = scope.attrs["body"][-1]
        self.assertEqual(chain.attrs["else"][0].kind, "return")

    def test_one_arm_covering_bool_returns(self):
        source = "fn pick(flag: bool) -> i32 { match flag { true, false { return 1 } } }\nfn main() {}\n"
        self.assertEqual(compile_source(source)[3], [])

    def test_wildcard_copied_into_nested_match_may_cover_nothing(self):
        source = ("enum Op { Neg, Not }\nenum Token { Operator(Op), End }\n"
                  "fn f(t: Token) -> i32 { match t { Token.Operator(Op.Neg) { return 1 } Token.Operator(Op.Not) { return 2 } _ { return 3 } } }\n"
                  "fn main() {}\n")
        self.assertEqual(compile_source(source)[3], [])

    def test_several_variant_arm_tests_each_tag(self):
        source = ("enum Op { Add, Sub, Halt }\n"
                  "fn f(op: Op) -> i32 { match op { Op.Add, Op.Sub { return 1 } Op.Halt { return 2 } } }\nfn main() {}\n")
        ast, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        arm = ast.children[1].children[0].attrs["arms"][0]
        self.assertEqual(arm.attrs["tags"], [1, 2])

    def test_formatter_spaces_several_variant_arms(self):
        from crank_lang.tooling.source_formatter import format_source
        fixture = (ROOT / "tests/pass/match-several-variants.crk").read_text()
        self.assertEqual(format_source(fixture), fixture)
        self.assertEqual(format_source("fn f(x: i32) {\n    match x {\n        1,2..=3{ }\n        _ { }\n    }\n}\n"),
                         "fn f(x: i32) {\n    match x {\n        1, 2..=3 { }\n        _ { }\n    }\n}\n")

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_fixtures_agree_on_four_backends(self):
        for name in FIXTURES:
            path = ROOT / "tests/pass" / name
            with self.subTest(name), tempfile.TemporaryDirectory() as temp:
                interpreter = run(sys.executable, "crank", "run", path)
                self.assertEqual(interpreter.returncode, 0, interpreter.stdout + interpreter.stderr)
                expected = interpreter.stdout.splitlines()[0]
                outputs = {}
                for label, flags in (("native", ["--target", "native"]),
                                     ("clang-wasm", ["--target", "wasm", "--wasm-backend", "clang"]),
                                     ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
                    out = Path(temp) / label
                    built = run(sys.executable, "crank", "build", *flags, "-o", out, path)
                    self.assertEqual(built.returncode, 0, label + built.stdout + built.stderr)
                    ran = run(out / host_target().program_name) if label == "native" else run("node", "runtime/js/wasm-call.mjs", out, "__run")
                    self.assertEqual(ran.returncode, 0, label + ran.stderr)
                    outputs[label] = ran.stdout.strip()
                self.assertEqual(outputs, dict.fromkeys(outputs, expected))


if __name__ == "__main__":
    unittest.main()

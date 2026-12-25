"""Module constants and transparent type aliases agree on all four backends."""
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.integer_types import INTEGER_RANGES
from crank_lang.interpreter.runtime import Interpreter

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = (ROOT / "tests/pass/const-alias.crk", ROOT / "tests/pass/const-export/main.crk",
            ROOT / "tests/pass/const-shadow/main.crk", ROOT / "tests/pass/const-qualified/main.crk",
            ROOT / "tests/pass/const-import-chain/main.crk", ROOT / "tests/pass/const-lowest/main.crk",
            ROOT / "tests/pass/constant-tables.crk", ROOT / "tests/pass/constant-tables-import/main.crk")
REJECTS = {
    "const-call-initialiser.crk": "E705",
    "const-overflow.crk": "E706",
    "const-below-lowest.crk": "E706",
    "const-negated-lowest.crk": "E706",
    "const-divide-by-zero.crk": "E706",
    "const-cycle.crk": "E707",
    "const-capability-type.crk": "E708",
    "type-alias-cycle.crk": "E709",
    "const-declared-type.crk": "E103",
    "const-reads-refused-type.crk": "E708",
    "const-negated-text.crk": "E705",
}


def run(*args):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=120, cwd=ROOT)


class ConstantAliasTests(unittest.TestCase):
    def test_reject_fixtures_report_their_code(self):
        for name, code in REJECTS.items():
            with self.subTest(name):
                diagnostics = compile_source((ROOT / "tests/reject" / name).read_text())[3]
                self.assertEqual([d.code for d in diagnostics][:1], [code])

    def test_a_constant_may_be_read_before_its_alias_is_resolved(self):
        ast, _, _, diagnostics = compile_source("const N: i32 = Z + 1\ntype Whole = i32\nconst Z: Whole = 3\nfn get() -> i32 { return N }\n")
        self.assertEqual(diagnostics, [])
        self.assertEqual(ast.children[0].children[0].children[0].value, 4)

    def test_reading_a_refused_constant_reports_only_its_type(self):
        for ty, code in (("ref i32", "E708"), ("f64", "E705"), ("Bad!i32", "E705"), ("fn(i32) -> i32", "E705"), ("Buffer(u8)", "E708"),
                         ("ref [Z]i32", "E705")):
            with self.subTest(ty):
                diagnostics = compile_source(f"error Bad {{ X }}\nconst N: i32 = 10 / Z\nconst Z: {ty} = 1\nfn main() {{}}\n")[3]
                self.assertEqual({(d.code, d.token.line) for d in diagnostics}, {(code, 3)})

    def test_random_constants_equal_the_run_time_value(self):
        """Each operator over each scalar type: the folded value, or E706 where the running expression traps."""
        chosen = random.Random(303)
        for _ in range(250):
            ty = chosen.choice([*sorted(INTEGER_RANGES), "bool"])
            low, high = INTEGER_RANGES.get(ty, (0, 1))
            values = []

            def expression(depth):
                if depth == 0 or chosen.random() < .15:
                    value = chosen.choice([0, 1, 2, 3, 7, high, high - 1, low, low + 1, high // 2 + 1, -1, -7])
                    values.append(("false", "true")[value & 1] if ty == "bool" else str(min(max(value, low), high)))
                    return f"v{len(values) - 1}"
                if ty == "bool": return f"({expression(depth - 1)} {chosen.choice(['and', 'or', '==', '!='])} {expression(depth - 1)})"
                if chosen.random() < .2: return f"{chosen.choice('-~')}({expression(depth - 1)})"
                return f"({expression(depth - 1)} {chosen.choice('+ - * / % & | ^ << >>'.split())} {expression(depth - 1)})"

            text = expression(chosen.randrange(1, 4))
            constants = "".join(f"const v{i}: {ty} = {value}\n" for i, value in enumerate(values))
            given = "".join(f"fn g{i}() -> {ty} {{ return {value} }}\n" for i, value in enumerate(values))
            locals_ = "".join(f"    let v{i} = g{i}()\n" for i in range(len(values)))
            _, _, checker, folded = compile_source(f"{constants}const RESULT: {ty} = {text}\nfn probe() -> {ty} {{ return RESULT }}\n")
            _, _, running, diagnostics = compile_source(f"{given}fn probe() -> {ty} {{\n{locals_}    return {text}\n}}\n")
            with self.subTest(ty=ty, text=text, values=values):
                self.assertEqual(diagnostics, [])
                try: expected = Interpreter(running).run("probe")
                except Fault: self.assertEqual([d.code for d in folded], ["E706"])
                else:
                    self.assertEqual(folded, [])
                    self.assertEqual(Interpreter(checker).run("probe"), expected)

    def test_constants_leave_no_declaration_behind(self):
        ast, _, _, diagnostics = compile_source("const N: i32 = 3\ntype Count = i32\nfn get() -> Count { return N }\nfn main() {}\n")
        self.assertEqual(diagnostics, [])
        self.assertEqual([n.kind for n in ast.children], ["fn", "fn"])
        returned = ast.children[0].children[0].children[0]
        self.assertEqual((returned.kind, returned.value), ("literal", 3))

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_fixtures_agree_on_four_backends(self):
        for fixture in FIXTURES:
            with self.subTest(fixture.name):
                self.check_four_backends(fixture)

    def test_imported_constants_follow_the_local_rules(self):
        for name, code in {"const-import-hidden": "E705", "const-import-overflow": "E706",
                           "const-import-cycle": "E707", "const-import-module-cycle": "E201"}.items():
            with self.subTest(name):
                checked = run(sys.executable, "crank", "check", ROOT / "tests/reject" / name / "main.crk")
                self.assertNotEqual(checked.returncode, 0)
                self.assertIn(f"error[{code}]", checked.stdout + checked.stderr)
        cycle = run(sys.executable, "crank", "check", ROOT / "tests/reject/const-import-cycle/main.crk")
        self.assertIn("A -> B -> A", cycle.stdout + cycle.stderr)

    def test_private_constant_is_not_importable(self):
        checked = run(sys.executable, "crank", "check", ROOT / "tests/reject/const-private-import/main.crk")
        self.assertIn("E204", checked.stdout + checked.stderr)

    def test_qualified_and_selected_constants_emit_the_same_code(self):
        with tempfile.TemporaryDirectory() as temp:
            root, built = Path(temp), []
            (root / "lim.crk").write_text("pub const N: usize = 3\npub const T: [3]u64 = [3]u64 { 7, 8, 9 }\n")
            for label, imported, prefix in (("selected", "import lim.{N, T}", ""), ("qualified", 'import "project:lim"', "lim.")):
                source = root / "main.crk"
                source.write_text(f"{imported}\nfn main() {{\n let a = [{prefix}N]u64 {{ 1, 2, 3 }}\n"
                                  f" print(a[1] + {prefix}T[{prefix}N - 1])\n}}\n")
                made = run(sys.executable, "crank", "build", "--release", "--target", "wasm", "--wasm-backend", "direct",
                           "-o", root / label, source)
                self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
                built.append((root / label / "module.wasm").read_bytes())
            self.assertEqual(built[0], built[1])

    def check_four_backends(self, FIXTURE):
        with tempfile.TemporaryDirectory() as temp:
            interpreter = run(sys.executable, "crank", "run", FIXTURE)
            self.assertEqual(interpreter.returncode, 0, interpreter.stdout + interpreter.stderr)
            expected = interpreter.stdout.strip()
            outputs = {}
            for label, flags in (("native", ["--target", "native"]),
                                 ("clang-wasm", ["--target", "wasm", "--wasm-backend", "clang"]),
                                 ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
                out = Path(temp) / label
                built = run(sys.executable, "crank", "build", *flags, "-o", out, FIXTURE)
                self.assertEqual(built.returncode, 0, label + built.stdout + built.stderr)
                ran = run(out / host_target().program_name) if label == "native" else run("node", "runtime/js/wasm-call.mjs", out, "__run")
                self.assertEqual(ran.returncode, 0, label + ran.stderr)
                outputs[label] = ran.stdout.strip()
            self.assertEqual(outputs, dict.fromkeys(outputs, expected))


if __name__ == "__main__":
    unittest.main()

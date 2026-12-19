"""Module constants and transparent type aliases agree on all four backends."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import compile_source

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
}


def run(*args):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=120, cwd=ROOT)


class ConstantAliasTests(unittest.TestCase):
    def test_reject_fixtures_report_their_code(self):
        for name, code in REJECTS.items():
            with self.subTest(name):
                diagnostics = compile_source((ROOT / "tests/reject" / name).read_text())[3]
                self.assertEqual([d.code for d in diagnostics][:1], [code])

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

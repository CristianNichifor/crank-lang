"""Module constants and transparent type aliases agree on all four backends."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from frontend import compile_source

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = (ROOT / "tests/pass/const-alias.uni", ROOT / "tests/pass/const-export/main.uni",
            ROOT / "tests/pass/const-shadow/main.uni")
REJECTS = {
    "const-call-initialiser.uni": "E705",
    "const-string-type.uni": "E705",
    "const-overflow.uni": "E706",
    "const-divide-by-zero.uni": "E706",
    "const-cycle.uni": "E707",
    "const-capability-type.uni": "E708",
    "type-alias-cycle.uni": "E709",
    "const-declared-type.uni": "E103",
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

    def test_private_constant_is_not_importable(self):
        checked = run(sys.executable, "uni.py", "check", ROOT / "tests/reject/const-private-import/main.uni")
        self.assertIn("E204", checked.stdout + checked.stderr)

    def check_four_backends(self, FIXTURE):
        with tempfile.TemporaryDirectory() as temp:
            interpreter = run(sys.executable, "uni.py", "run", FIXTURE)
            self.assertEqual(interpreter.returncode, 0, interpreter.stdout + interpreter.stderr)
            expected = interpreter.stdout.splitlines()[0]
            outputs = {}
            for label, flags in (("native", ["--target", "native"]),
                                 ("clang-wasm", ["--target", "wasm", "--wasm-backend", "clang"]),
                                 ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
                out = Path(temp) / label
                built = run(sys.executable, "uni.py", "build", *flags, "-o", out, FIXTURE)
                self.assertEqual(built.returncode, 0, label + built.stdout + built.stderr)
                ran = run(out / "program") if label == "native" else run("node", "wasm-call.mjs", out, "__run")
                self.assertEqual(ran.returncode, 0, label + ran.stderr)
                outputs[label] = ran.stdout.strip()
            self.assertEqual(outputs, dict.fromkeys(outputs, expected))


if __name__ == "__main__":
    unittest.main()

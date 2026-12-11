"""Wildcard, literal, range and nested match arms agree on all four backends."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from frontend import compile_source

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ("match-wildcard-literals.uni", "match-wildcard-owner.uni", "match-nested.uni")
REJECTS = {
    "match-wildcard-not-last.uni": "E700", "match-wildcard-duplicate.uni": "E700",
    "match-literal-overlap.uni": "E701", "match-literal-type.uni": "E701",
    "match-literal-out-of-range.uni": "E701", "match-literal-non-exhaustive.uni": "E702",
    "match-bool-non-exhaustive.uni": "E702", "match-string-scrutinee.uni": "E704",
    "match-float-scrutinee.uni": "E704", "match-nested-too-deep.uni": "E703",
    "match-nested-non-exhaustive.uni": "E192",
}


def run(*args):
    return subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=120, cwd=ROOT)


class MatchPatternTests(unittest.TestCase):
    def test_reject_fixtures_report_their_code(self):
        for name, code in REJECTS.items():
            with self.subTest(name):
                diagnostics = compile_source((ROOT / "tests/reject" / name).read_text())[3]
                self.assertEqual([d.code for d in diagnostics][:1], [code])

    def test_covering_literal_match_leaves_the_last_arm_untested(self):
        source = "fn pick(flag: bool) -> i32 { match flag { true { return 1 } false { return 2 } } }\nfn main() {}\n"
        ast, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        scope = ast.children[0].children[0] if ast.children[0].kind == "fn" else None
        self.assertIsNotNone(scope)
        chain = scope.attrs["body"][-1]
        self.assertEqual(chain.attrs["else"][0].kind, "return")

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_fixtures_agree_on_four_backends(self):
        for name in FIXTURES:
            path = ROOT / "tests/pass" / name
            with self.subTest(name), tempfile.TemporaryDirectory() as temp:
                interpreter = run(sys.executable, "uni.py", "run", path)
                self.assertEqual(interpreter.returncode, 0, interpreter.stdout + interpreter.stderr)
                expected = interpreter.stdout.splitlines()[0]
                outputs = {}
                for label, flags in (("native", ["--target", "native"]),
                                     ("clang-wasm", ["--target", "wasm", "--wasm-backend", "clang"]),
                                     ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
                    out = Path(temp) / label
                    built = run(sys.executable, "uni.py", "build", *flags, "-o", out, path)
                    self.assertEqual(built.returncode, 0, label + built.stdout + built.stderr)
                    ran = run(out / "program") if label == "native" else run("node", "wasm-call.mjs", out, "__run")
                    self.assertEqual(ran.returncode, 0, label + ran.stderr)
                    outputs[label] = ran.stdout.strip()
                self.assertEqual(outputs, dict.fromkeys(outputs, expected))


if __name__ == "__main__":
    unittest.main()

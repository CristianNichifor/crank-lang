"""E712: a function that calls itself on every path is rejected before any backend runs."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from frontend import Fault
from ir import lower
from modules import compile_path

ROOT = Path(__file__).resolve().parent.parent
HELPERS = """fn spend(n: i32) -> !i32 { if n == 0 { return fail("spent") } return n - 1 }
fn note(n: i32) {}
"""
# Each body belongs to fn f(n: i32) -> !i32.
ENDLESS = {
    "sequence": "let next = try f(n + 1) return next",
    "nested argument": "note(try f(n)) return 1",
    "left of catch": "return f(n) catch 1",
    "condition": "if (try f(n)) > 0 { return 1 } return 2",
    "both branches": "if n > 0 { return f(n - 1) } else { return f(n + 1) }",
    "unsafe block": "unsafe { return f(n) }",
    "literal match": "match n { 0 { return f(1) } _ { return f(0) } }",
}
LEGAL = {
    "early return": "if n > 9 { return n } return f(n + 1)",
    "missing else": "if n > 9 { return f(n - 1) } return n",
    "error before the call": "let left = try spend(n) return f(left)",
    "error in an argument": "return f(try spend(n))",
    "assertion before the call": "assert(n < 5) return f(n + 1)",
    "right of and": "let more = n < 5 and (f(n + 1) catch 0) > 0 if more { return 1 } return 0",
    "right of catch": "return spend(n) catch (try f(n + 1))",
    "loop body": "mut i = n while i < 5 { i += 1 return f(i) } return i",
    "break out of an endless loop": "while true { if n > 5 { break } return f(n + 1) } return n",
    "one arm": "match n { 0 { return 0 } _ { return f(0) } }",
    "another function first": "return g(n)",
}


def code(source):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        try:
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics: return diagnostics[0].code, diagnostics[0].token.line
            lower(checker)
        except Fault as fault: return fault.diagnostic.code, fault.diagnostic.token.line
        return None


def program(body):
    return f"{HELPERS}fn f(n: i32) -> !i32 {{ {body} }}\nfn g(n: i32) -> !i32 {{ return f(n) }}\nfn main() {{ print(f(1) catch 0) }}\n"


class SelfRecursionTests(unittest.TestCase):
    def test_every_path_recurses(self):
        for name, body in ENDLESS.items():
            with self.subTest(name): self.assertEqual(code(program(body)), ("E712", 3))

    def test_a_path_that_may_stop_is_legal(self):
        for name, body in LEGAL.items():
            with self.subTest(name): self.assertIsNone(code(program(body)))

    def test_an_ownership_error_is_reported_first(self):
        self.assertEqual(code("fn f(b: Buffer(u8)) { f(move b) f(move b) }\nfn main() {}\n")[0], "E160")

    @unittest.skipUnless(shutil.which("clang"), "needs clang")
    def test_backends_agree(self):
        fixture = ROOT / "tests/reject/self-recursion-direct.crk"
        with tempfile.TemporaryDirectory() as temp:
            reports = set()
            for arguments in (["run"], ["build", "--target", "native", "-o", temp],
                              ["build", "--target", "wasm", "--wasm-backend", "clang", "-o", temp],
                              ["build", "--target", "wasm", "--wasm-backend", "direct", "-o", temp]):
                done = subprocess.run([sys.executable, "crank", *arguments, str(fixture)], cwd=ROOT,
                                      capture_output=True, text=True, timeout=120)
                self.assertNotEqual(done.returncode, 0)
                reports.add((done.stdout + done.stderr).split("\n  help")[0])
            report, = reports
            self.assertIn(":2:1: error[E712]", report)


if __name__ == "__main__":
    unittest.main()

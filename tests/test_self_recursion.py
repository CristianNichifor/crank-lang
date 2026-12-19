"""E712: a function, or a cycle of functions, that calls on every path is rejected before any backend runs."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parent.parent
HELPERS = """error Error { Spent = "spent" }
fn spend(n: i32) -> Error!i32 { if n == 0 { fail Error.Spent } return n - 1 }
fn note(n: i32) {}
"""
# Each body belongs to fn f(n: i32) -> Error!i32.
ENDLESS = {
    "sequence": "let next = try f(n + 1) return next",
    "nested argument": "note(try f(n)) return 1",
    "left of catch": "return f(n) catch 1",
    "condition": "if (try f(n)) > 0 { return 1 } return 2",
    "both branches": "if n > 0 { return f(n - 1) } else { return f(n + 1) }",
    "unsafe block": "unsafe { return f(n) }",
    "literal match": "match n { 0 { return f(1) } _ { return f(0) } }",
    "mutual with the helper": "return g(n)",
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
    return f"{HELPERS}fn f(n: i32) -> Error!i32 {{ {body} }}\nfn g(n: i32) -> Error!i32 {{ return f(n) }}\nfn main() {{ print(f(1) catch 0) }}\n"


MUTUAL = "fn f(n: i32) -> i32 {{ {first} }}\nfn g(n: i32) -> i32 {{ {second} }}\nfn h(n: i32) -> i32 {{ {third} }}\nfn main() {{ print(f(1)) }}\n"
CYCLES = {
    "pair": ("return g(n)", "return f(n)", "return n", "f -> g -> f"),
    "three": ("return g(n)", "let x = h(n) return x", "return f(n)", "f -> g -> h -> f"),
    "inside a sum": ("return g(n) + 1", "return n + f(n)", "return n", "f -> g -> f"),
    "second cycle only": ("if n > 3 { return n } return g(n)", "return h(n)", "return g(n)", "g -> h -> g"),
}
LEGAL_CYCLES = {
    "base case": "if n == 0 { return 0 } return g(n - 1)",
    "error path": "assert(n < 9) return g(n)",
    "right of and": "if n > 2 and g(n) > 0 { return 1 } return 2",
}


class MutualRecursionTests(unittest.TestCase):
    def test_a_cycle_that_calls_on_every_path_names_the_cycle(self):
        for name, (first, second, third, cycle) in CYCLES.items():
            with self.subTest(name):
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "main.crk"
                    path.write_text(MUTUAL.format(first=first, second=second, third=third))
                    try:
                        _, checker, diagnostics, _ = compile_path(path)
                        lower(checker)
                    except Fault as fault: found = fault.diagnostic
                    else: self.fail("accepted")
                    self.assertEqual(found.code, "E712")
                    self.assertIn(cycle, found.message)

    def test_a_cycle_with_a_path_that_stops_is_legal(self):
        for name, first in LEGAL_CYCLES.items():
            with self.subTest(name):
                source = MUTUAL.format(first=first, second="return f(n)", third="return n")
                self.assertIsNone(code(source))

    def test_a_calls_chain_without_a_cycle_is_legal(self):
        self.assertIsNone(code(MUTUAL.format(first="return g(n)", second="return h(n)", third="return n")))

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_backends_agree(self):
        with tempfile.TemporaryDirectory() as temp:
            for fixture in ("tests/reject/self-recursion-mutual.crk", "tests/reject/self-recursion-cycle-of-three.crk"):
                reports = set()
                for arguments in (["run"], ["build", "--target", "native", "-o", temp],
                                  ["build", "--target", "wasm", "--wasm-backend", "clang", "-o", temp],
                                  ["build", "--target", "wasm", "--wasm-backend", "direct", "-o", temp]):
                    done = subprocess.run([sys.executable, "crank", *arguments, str(ROOT / fixture)], cwd=ROOT,
                                          capture_output=True, text=True, timeout=120)
                    self.assertNotEqual(done.returncode, 0)
                    reports.add((done.stdout + done.stderr).split("\n  help")[0])
                report, = reports
                self.assertIn("error[E712]", report)
                self.assertRegex(report, r"\w+ -> \w+ -> \w+")

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
    def test_legal_cycle_runs_and_traps_alike_on_four_backends(self):
        for fixture, expected in (("tests/pass/mutual-recursion.crk", "false"), ("tests/trap/mutual-recursion-bounds.crk", None)):
            with tempfile.TemporaryDirectory() as temp:
                results = {}
                interpreted = subprocess.run([sys.executable, "crank", "run", str(ROOT / fixture)], cwd=ROOT,
                                             capture_output=True, text=True, timeout=120)
                results["run"] = (interpreted.returncode == 0, interpreted.stdout.splitlines()[0] if expected else "R004" in interpreted.stderr + interpreted.stdout)
                for label, flags in (("native", ["--target", "native"]),
                                     ("clang-wasm", ["--target", "wasm", "--wasm-backend", "clang"]),
                                     ("direct-wasm", ["--target", "wasm", "--wasm-backend", "direct"])):
                    out = Path(temp) / label
                    built = subprocess.run([sys.executable, "crank", "build", *flags, "-o", str(out), str(ROOT / fixture)],
                                           cwd=ROOT, capture_output=True, text=True, timeout=120)
                    self.assertEqual(built.returncode, 0, label + built.stdout + built.stderr)
                    ran = (subprocess.run([str(out / host_target().program_name)], capture_output=True, text=True, timeout=60) if label == "native"
                           else subprocess.run(["node", "runtime/js/wasm-call.mjs", str(out), "__run"], cwd=ROOT, capture_output=True, text=True, timeout=60))
                    results[label] = (ran.returncode == 0, ran.stdout.strip() if expected else ran.returncode != 0)
                if expected: self.assertEqual(set(results.values()), {(True, expected)}, results)
                else:
                    self.assertTrue(results["run"][1], results)
                    for label in ("native", "clang-wasm", "direct-wasm"): self.assertEqual(results[label], (False, True), (label, results))


class SelfRecursionTests(unittest.TestCase):
    def test_every_path_recurses(self):
        for name, body in ENDLESS.items():
            with self.subTest(name): self.assertEqual(code(program(body)), ("E712", 4))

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

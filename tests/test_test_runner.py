"""crank test: filters and isolation on every backend."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import run_tests
from backend import build
from conformance import checked, command
from direct_wasm import build as build_direct

BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")
TOOLS = unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "Clang and Node required")


def crank_test(*args):
    run = command([sys.executable, ROOT / "crank", "test", *args], timeout=120)
    return run.returncode, run.stdout.decode(), run.stderr.decode()


class InterpreterRunnerTests(unittest.TestCase):
    def source(self, text):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "runner.crk"
        path.write_text(text)
        return path

    def test_filter_selects_by_substring(self):
        status, out, _ = crank_test("--filter", "sort", self.source(
            'test "sort empty" {}\ntest "merge" { assert(false) }\ntest "stable sort" {}\n'))
        self.assertEqual(status, 0)
        self.assertEqual(out.splitlines(), ["selected 2 of 3 tests matching 'sort'", "PASS sort empty",
                                            "PASS stable sort", "2/2 tests passed"])

    def test_filter_without_a_match_fails(self):
        source = self.source('test "present" {}\n')
        for backend in (*BACKENDS, "all"):
            with self.subTest(backend=backend):
                status, out, err = crank_test("--backend", backend, "--filter", "absent", source)
                self.assertEqual((status, out), (1, ""))
                self.assertIn("--filter 'absent' matches none of the 1 tests in", err)

    def test_output_limit_is_per_test(self):
        source = self.source('test "loud" { mut i = 0 while i < 20000 { print("xxxxxxxx") i += 1 } }\n'
                             'test "quiet" { print("heard") }\n')
        status, out, _ = crank_test("--steps", "1000000", source)
        self.assertEqual(status, 1)
        self.assertIn("FAIL loud\nheard\nPASS quiet\n1/2 tests passed\n1 failed:\n", out)


@TOOLS
class CompiledRunnerTests(unittest.TestCase):
    def outcomes(self, text, timeout):
        """{backend: outcomes} of the tests in text."""
        results = {}
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "main.crk"
            source.write_text(text)
            for backend in BACKENDS[1:]:
                ir, folder = checked(source), Path(temporary) / backend
                if backend == "direct-wasm": _, manifest = build_direct(ir, folder, trap_reports=True)
                else: _, manifest = build(ir, folder, target=backend)
                found = run_tests.cases(ir.tests, source)
                results[backend] = [(case.name, outcome) for case, outcome in
                                    run_tests.RUNNERS[backend](folder, manifest, found, timeout)]
        return results

    def test_a_hanging_test_costs_only_itself(self):
        results = self.outcomes('test "before" { print("a") }\n'
                                'test "hangs" { mut i = 0 while i < 2 { i = 1 } }\n'
                                'test "after" { print("b") }\n', timeout=2)
        for backend, found in results.items():
            with self.subTest(backend=backend):
                self.assertEqual([(name, outcome.ended, outcome.output) for name, outcome in found],
                                 [("before", None, "a\n"), ("hangs", "no result after 2 s", ""), ("after", None, "b\n")])


class NativeOutcomeTests(unittest.TestCase):
    def test_only_a_signal_after_a_report_is_a_trap(self):
        report = "main.crk:1:2: error[R004]: Index\n"
        trap = run_tests._native_outcome(-4, 15, "", "note\n" + report)
        self.assertEqual((trap.code, trap.ended, trap.errors), ("R004", report.rstrip(), "note\n"))
        self.assertIsNone(run_tests._native_outcome(1, 15, "", report).code)
        crash = run_tests._native_outcome(-11, 15, "", "")
        self.assertEqual((crash.code, crash.ended), (None, "killed by SIGSEGV without a trap report"))


if __name__ == "__main__":
    unittest.main()

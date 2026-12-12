"""crank test: filters, expected traps, isolation and the failure summary on every backend."""
import json
import re
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import run_tests
from backend import build
from conformance import checked, command
from direct_wasm import build as build_direct
from frontend import Fault, compile_source
from source_formatter import format_source

TRAPS = ROOT / "tests/fixtures/test-traps.crk"
FAILURES = ROOT / "tests/fixtures/test-failures.crk"
TRY_FAILURES = ROOT / "tests/fixtures/test-try-failures.crk"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")
TOOLS = unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "Clang and Node required")


def crank_test(*args):
    run = command([sys.executable, ROOT / "crank", "test", *args], timeout=120)
    return run.returncode, run.stdout.decode(), run.stderr.decode()


def checked_source(text):
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "main.crk"
        path.write_text(text)
        return checked(path)


class ExpectedTrapSyntaxTests(unittest.TestCase):
    def codes(self, source):
        return [d.code for d in compile_source(source)[3]]

    def test_only_portable_codes_are_accepted(self):
        for code in ("R404", "R001", "R099", "E101", "nothing", "", "4"):
            with self.subTest(code=code):
                self.assertEqual(self.codes(f'test "t" traps {code} {{ assert(true) }}\nfn main() {{}}'), ["E717"])
        self.assertEqual(self.codes('test "t" traps R004 { assert(true) }\nfn main() {}'), [])

    def test_traps_is_not_reserved(self):
        self.assertEqual(self.codes('fn main() { let traps = 1 print(traps) }'), [])

    def test_formatter_keeps_the_clause(self):
        self.assertEqual(format_source('test "t"   traps  R004{assert(true)}\n'), 'test "t" traps R004 {assert(true)}\n')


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

    def test_json_lists_the_failures(self):
        status, out, _ = crank_test("--json", FAILURES)
        self.assertEqual(status, 1)
        self.assertEqual(len(json.loads(out)["failed"]), 4)


    def test_try_needs_no_bridge_warning(self):
        status, out, err = crank_test(ROOT / "tests/pass/test-try.crk")
        self.assertEqual(status, 0, err)
        self.assertNotIn("W311", out + err)


@TOOLS
class CompiledRunnerTests(unittest.TestCase):
    def test_expected_traps_pass_on_four_backends(self):
        status, out, err = crank_test("--backend", "all", TRAPS)
        self.assertEqual(status, 0, out + err)
        self.assertEqual(out.count("8/8 tests passed"), 4, out)
        self.assertEqual(out.count("before the trap"), 4, out)
        self.assertNotIn("FAIL", out)

    def test_failures_do_not_hide_other_results(self):
        status, out, err = crank_test("--backend", "all", FAILURES)
        self.assertEqual(status, 1)
        self.assertEqual(out.count("2/6 tests passed"), 4, out)
        self.assertEqual(out.count("output before the failure"), 4, out)
        listed = out[out.index("16 failed:"):]
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                label = "" if backend == "interpreter" else f"[{backend}] "
                self.assertIn(f"PASS {label}last passes", out)
                for position, name, reason in (
                        ("9:1", "plain trap", f"{FAILURES}:4:18: error[R004]: Index"),
                        ("11:1", "plain assertion", f"{FAILURES}:13:14: error[R010]: Assertion failed"),
                        ("16:1", "no trap", "expected trap R004, but the test finished without a trap"),
                        ("18:1", "other trap", f"expected trap R004, got {FAILURES}:18:41: error[R010]: Assertion")):
                    self.assertIn(f"  {FAILURES}:{position}: {name} [{backend}]: {reason}", listed)

    def test_a_failed_try_names_its_error_and_line(self):
        status, out, err = crank_test("--backend", "all", TRY_FAILURES)
        self.assertEqual(status, 1)
        self.assertEqual(out.count("2/10 tests passed"), 4, out)
        self.assertEqual(out.count("heard\n2 0\ncleanup\n"), 4, out)
        self.assertEqual(out.count("0 8\n"), 4, out)
        for leaked in ("never", "\x01", "\x02", "SKIP", "Assertion"):
            self.assertNotIn(leaked, out + err)
        listed = out[out.index("32 failed:"):]
        for backend in BACKENDS:
            for start, name, line, text in (
                    ("22:1", "typed", "27:16", "Fault.Broken"), ("31:1", "string in a loop", "34:22", "no luck"),
                    ("39:1", "held result", "42:17", "no luck"), ("46:1", "owner", "46:27", "two\nlines"),
                    ("48:1", "builtin", "51:5", "buffer full"), ("54:1", "slab", "58:18", "slab full"),
                    ("62:1", "checked arithmetic", "64:15", "integer overflow")):
                with self.subTest(backend=backend, test=name):
                    self.assertIn(f"  {TRY_FAILURES}:{start}: {name} [{backend}]: {TRY_FAILURES}:{line}: error: {text}\n", listed)
            self.assertIn(f"an error is not the trap [{backend}]: expected trap R010, got {TRY_FAILURES}:69:11: error: Fault.Late\n", listed)

    def test_try_changes_only_the_test_that_uses_it(self):
        plain = ('fn value() -> !i32 { return 1 }\nfn main() { print(value() catch 2) }\n'
                 'test "plain" { assert_eq(value() catch 2, 1) }\n')
        program = checked_source(plain)
        self.assertEqual([t.value for t in program.tests], ["__test_0"])
        self.assertEqual(program.tests[0].attrs["return"].name, "void")
        self.assertFalse([name for name in program.functions if "failed" in name or "body" in name])
        both = checked_source(plain + 'test "try" { assert_eq(try value(), 1) }\n')
        self.assertEqual(sorted(set(both.functions) - set(program.functions)), ["__test_1", "__test_1_body", "__test_failed"])
        shown = [re.sub(r"'[^']*main.crk'", "", str(p.functions["__test_0"].dump())) for p in (program, both)]
        self.assertEqual(*shown)

    def test_filter_on_compiled_backends(self):
        for backend in BACKENDS[1:]:
            with self.subTest(backend=backend):
                status, out, err = crank_test("--backend", backend, "--filter", "overflow", TRAPS)
                self.assertEqual(status, 0, err)
                self.assertEqual(out.splitlines(), [
                    "selected 2 of 8 tests matching 'overflow'", f"PASS [{backend}] overflow",
                    f"PASS [{backend}] stack overflow", f"[{backend}] 2/2 tests passed"])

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

    def test_direct_wasm_gap_is_a_visible_skip(self):
        import contextlib
        import io
        import crank
        from frontend import Token
        refusal = Fault("W001", "Direct Wasm: unsupported", Token("id", "x", 0, 1, 1, 1))
        out = io.StringIO()
        with patch("direct_wasm.build", side_effect=refusal), contextlib.redirect_stdout(out), \
                patch.object(sys, "argv", ["crank", "test", "--backend", "all", str(TRAPS)]):
            self.assertEqual(crank.main(), 0)
        self.assertIn("SKIP [direct-wasm] ", out.getvalue())
        self.assertIn("Direct Wasm: unsupported", out.getvalue())

    def test_release_build_has_no_test_hook(self):
        with tempfile.TemporaryDirectory() as temporary:
            for optimize in (False, True):
                folder = Path(temporary) / str(optimize)
                build(checked(TRAPS), folder, target="native", optimize=optimize)
                self.assertEqual("crank_watch_stack" in (folder / "module.c").read_text(), not optimize)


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

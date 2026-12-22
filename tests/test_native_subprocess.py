"""Windows' fork-free runner, also exercised against the POSIX runner."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.tooling import native_test_child, run_tests
from tools.checks.conformance import checked

FIXTURES = Path(__file__).parent / "fixtures"


class NativeSubprocessTests(unittest.TestCase):
    def test_windows_termination_needs_an_exception_and_a_report(self):
        report = "source.crk:2:3: error[R004]: Index"
        def outcome(status, counts="", errors="note\n" + report + "\n"):
            return run_tests._subprocess_outcome(status, 1, "output", errors, counts)
        for status, counts in ((0xC000001D, ""), (0x80000003, ""), (1, "null")):
            self.assertEqual(outcome(status, counts), run_tests.Outcome(report, "R004", "output", "note\n"))
            self.assertIsNone(outcome(status, counts, "").code)
        for status in (0, 1, 0xC0000005, None):
            self.assertIsNone(outcome(status).code)
            self.assertIsNotNone(outcome(status).ended)
        self.assertEqual(outcome(0, "[2, 48]", ""), run_tests.Outcome(output="output", leaked=2, leaked_bytes=48))

    def test_windows_ctypes_fault_is_recorded_only_during_invocation(self):
        class Module:
            @staticmethod
            def entry():
                raise OSError("exception in guest")

        with patch.object(sys, "platform", "win32"), patch.object(native_test_child.ctypes, "CDLL") as load:
            load.return_value = Module()
            self.assertIsNone(native_test_child.invoke("module.so", "entry"))
            load.side_effect = OSError("loader error")
            with self.assertRaisesRegex(OSError, "loader error"):
                native_test_child.invoke("module.so", "entry")

    def test_windows_stack_guard_invokes_the_selected_test_once(self):
        from unittest.mock import Mock
        module = Mock(spec=["entry", "crank_run_guarded"])
        module.crank_run_guarded.side_effect = lambda entry: entry()
        with patch.object(sys, "platform", "win32"), patch.object(native_test_child.ctypes, "CDLL", return_value=module):
            self.assertEqual(native_test_child.invoke("module.so", "entry"), [None, None])
        module.crank_run_guarded.assert_called_once_with(module.entry)
        module.entry.assert_called_once_with()

    def test_windows_selects_subprocess_before_requesting_fork(self):
        with patch.object(sys, "platform", "win32"), patch.object(run_tests, "_run_native_subprocess") as runner:
            list(run_tests.run_native("build", {}, [], timeout=3))
            runner.assert_called_once_with(str(Path("build").resolve() / "module.so"), {}, [], 3)

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_real_trap_then_return_and_leak_counters(self):
        source = FIXTURES / "test-traps.crk"
        ir = checked(source)
        selected = run_tests.cases(ir.tests, source)[:2]
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "native tests"
            _, manifest = build(ir, out, target="native", native_artifact="shared", memory_limit=65536)
            results = list(run_tests._run_native_subprocess(str(out / "module.so"), manifest, selected, 15))
            self.assertEqual([case for case, _ in results], selected)
            for case, result in results:
                self.assertIsNone(run_tests.failure(case, result), result)
            self.assertEqual(results[0][1].output, "before the trap\n")
            self.assertEqual(results[1][1], run_tests.Outcome(leaked=0, leaked_bytes=0))
            if sys.platform != "win32":
                self.assertEqual(results, list(run_tests.run_native(out, manifest, selected)))

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_timeout_does_not_consume_the_next_test(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "timeout.crk"
            source.write_text('test "spin" { while true {} }\ntest "next" { print("after") }\n')
            ir = checked(source)
            out = Path(folder) / "out"
            _, manifest = build(ir, out, target="native", native_artifact="shared")
            cases = run_tests.cases(ir.tests, source)
            results = list(run_tests._run_native_subprocess(str(out / "module.so"), manifest, cases, 2))
            self.assertEqual(results[0][1].ended, "timed out waiting for a test result (--compiled-timeout-ms 2000)")
            self.assertEqual(results[1][1], run_tests.Outcome(output="after\n", leaked=0))

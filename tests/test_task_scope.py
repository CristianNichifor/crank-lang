"""Slice C1 of docs/CONCURRENCY-DESIGN.md on the four backends."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FIXTURE = ROOT / "tests" / "pass" / "task-scope.uni"
SELECTED = ROOT / "tests" / "exit" / "task-scope-selected-error.uni"
CANCEL = ROOT / "tests" / "pass" / "task-cancel.uni"
REJECTS = sorted((ROOT / "tests" / "reject").glob("task-*.uni"))
PLAIN = ROOT / "examples" / "errors.uni"


def run(*command, check=True):
    done = subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=120, cwd=ROOT)
    if check and done.returncode:
        raise AssertionError(f"{command}: {done.stdout}{done.stderr}")
    return done


def uni(*arguments, check=True):
    return run(sys.executable, ROOT / "uni.py", *arguments, check=check)


def build(source, folder, *options):
    uni("build", "-o", folder, *options, source)
    return Path(folder)


class TaskScopeTest(unittest.TestCase):
    def test_four_backends_agree(self):
        self.agree(FIXTURE, ["lends 411", "caught -3"])

    def test_cancellation_agrees_on_four_backends(self):
        self.agree(CANCEL, ["21", "103", "-1", "18"])

    def agree(self, fixture, expected):
        interpreter = [line for line in uni("run", fixture).stdout.splitlines() if "interpreter steps" not in line]
        for line in expected: self.assertIn(line, interpreter)
        with tempfile.TemporaryDirectory() as folder:
            native = build(fixture, Path(folder) / "native", "--target", "native")
            self.assertEqual(run(native / "program").stdout.splitlines(), interpreter, "native")
            for backend in ("clang", "direct"):
                wasm = build(fixture, Path(folder) / backend, "--target", "wasm", "--wasm-backend", backend)
                self.assertEqual(run("node", ROOT / "wasm-call.mjs", wasm, "__run").stdout.splitlines(), interpreter, backend)

    def test_selected_error_is_the_lowest_failing_spawn_index(self):
        expected = (1, "10\nstep two failed\n")
        with tempfile.TemporaryDirectory() as folder:
            native = build(SELECTED, Path(folder) / "native", "--target", "native")
            done = run(native / "program", check=False)
            self.assertEqual((done.returncode, done.stdout + done.stderr), expected, "native")
            for backend in ("clang", "direct"):
                wasm = build(SELECTED, Path(folder) / backend, "--target", "wasm", "--wasm-backend", backend)
                done = run("node", ROOT / "wasm-call.mjs", wasm, "__run", check=False)
                self.assertEqual((done.returncode, done.stdout + done.stderr), expected, backend)
        done = uni("run", SELECTED, check=False)
        self.assertEqual(done.returncode, 1)
        self.assertTrue((done.stdout + done.stderr).startswith(expected[1]), done.stdout + done.stderr)

    def test_embedded_tests_pass(self):
        uni("test", FIXTURE)

    def test_every_assigned_code_has_a_rejection(self):
        codes = set()
        for path in REJECTS:
            expected = path.read_text().splitlines()[0].removeprefix("// expect: ")
            done = uni("check", path, check=False)
            self.assertNotEqual(done.returncode, 0, path.name)
            self.assertIn(f"error[{expected}]", done.stdout + done.stderr, path.name)
            self.assertRegex(expected, r"E30[0-9]", path.name)
            codes.add(expected)
        self.assertLessEqual({"E300", "E301", "E302", "E303", "E306", "E307"}, codes)

    def test_a_program_without_tasks_never_loads_the_rewrite(self):
        probe = ("import sys; sys.argv = ['uni.py', 'check', sys.argv[1]]; import runpy\n"
                 "try: runpy.run_path(sys.argv[0] if False else 'uni.py', run_name='__main__')\n"
                 "except SystemExit: pass\n"
                 "print('task_forms' in sys.modules)")
        self.assertEqual(run(sys.executable, "-c", probe, PLAIN).stdout.splitlines()[-1], "False")
        self.assertEqual(run(sys.executable, "-c", probe, FIXTURE).stdout.splitlines()[-1], "True")


if __name__ == "__main__":
    unittest.main()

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
REQUEST = ROOT / "tests" / "pass" / "task-request-cancel.uni"
SHADOW = ROOT / "tests" / "pass" / "task-cancel-shadow.uni"
DEADLINE = ROOT / "tests" / "pass" / "task-deadline.uni"
LIVE_DEADLINE = ROOT / "tests" / "pass" / "task-deadline-live.uni"
ARGUMENTS = ROOT / "tests" / "pass" / "task-spawn-arguments.uni"
SPAWN_ERRORS = {"spawn-argument-type.uni": ("E103", ":10:40:"), "spawn-argument-count.uni": ("E108", ":10:39:")}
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

    def test_request_cancel_agrees_on_four_backends(self):
        self.agree(REQUEST, ["21", "-1", "7", "-2", "-3"])

    def test_deadline_agrees_on_four_backends(self):
        self.agree(DEADLINE, ["0", "-1", "-5", "13", "true", "-1", "13"])

    def test_running_task_notices_deadline_on_four_backends(self):
        self.agree(LIVE_DEADLINE, ["-3", "-3", "7"])

    def test_deadline_failure_reads_deadline_exceeded(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "deadline.uni"
            source.write_text(DEADLINE.read_text().replace("print(expired_now(test) catch -1)", "print(try expired_now(test))"))
            done = uni("run", source, check=False)
            self.assertEqual(done.returncode, 1)
            self.assertIn("deadline exceeded", done.stdout + done.stderr)

    def test_shadowed_token_name_agrees_on_four_backends(self):
        self.agree(SHADOW, ["55", "-1"])

    def test_owned_view_ref_and_mut_arguments_agree(self):
        self.agree(ARGUMENTS, ["arguments 1071", "arguments -1"])

    def test_spawn_argument_errors_point_at_the_spawn(self):
        for name, (code, place) in SPAWN_ERRORS.items():
            done = uni("check", ROOT / "tests" / "reject" / name, check=False)
            output = done.stdout + done.stderr
            first = output.splitlines()[0]
            self.assertIn(f"error[{code}]", first, name)
            self.assertIn(place, first, name)
            self.assertNotIn("__task", output, name)
            self.assertEqual(output.count("error["), 1, name)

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

    def test_user_code_never_writes_a_cancel_token(self):
        for name in ("cancel-token-assigned.uni", "cancel-token-mut-lent.uni"):
            done = uni("check", ROOT / "tests" / "reject" / name, check=False)
            self.assertIn("error[E110]: Cannot mutate cancel token 'cancel'", done.stdout + done.stderr, name)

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

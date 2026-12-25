"""Owned results of tasks at every way out of a task_scope: each is destroyed exactly once."""
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from tools.checks import task_exits  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402
from tools.checks.fuzz_differential import execute_checked  # noqa: E402

FIXTURE = ROOT / "tests" / "pass" / "task-sibling-failure.crk"
# Together the seeds have owners of every kind, nested scopes, cancellation and deadlines.
SEEDS = (3, 4)
SANITIZERS = ("address,undefined", "thread")
TOOLS = all(shutil.which(name) for name in ("node", "clang", "wasm-ld"))


class TaskExitTests(unittest.TestCase):
    @unittest.skipUnless(TOOLS, "needs node, clang and wasm-ld")
    def test_a_failed_sibling_releases_the_results_nobody_read(self):
        one = []
        for failing in range(4):
            one += ["drop 3", f"joined {-1 if failing else 0} 0", f"stepped {-1 if failing else 10} 0"]
        with tempfile.TemporaryDirectory() as folder:
            for name, result in execute_checked(checked(FIXTURE), Path(folder), False).items():
                with self.subTest(backend=name):
                    self.assertEqual((result["status"], result["output"].decode().splitlines()), ("exit:0", one * 2))
            self.sanitized(FIXTURE, Path(folder) / "threaded", "\n".join([*one, *one, ""]).encode())

    @unittest.skipUnless(TOOLS, "needs node, clang and wasm-ld")
    def test_generated_scopes_agree_and_leave_nothing_allocated(self):
        for seed in SEEDS:
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(task_exits.check(seed, folder), [])

    def sanitized(self, source, folder, expected):
        if sys.platform != "linux": self.skipTest("LeakSanitizer and ThreadSanitizer are run on Linux")
        for name, code, output, report in task_exits.threaded(source, folder, SANITIZERS):
            with self.subTest(sanitizer=name):
                if code is None: self.skipTest(f"no {name} sanitizer: {report[:200]}")
                self.assertEqual((code, output), (0, expected), report[:3000].decode(errors="replace"))
        text = "".join(path.read_text() for path in (folder / ".native-cache").glob("*.c"))
        # The results are in frames of the pool, which is where they were lost.
        self.assertEqual(sorted(re.findall(r"uni_task_group\(u_task_group_\d+, (\d+)", text)), ["2", "2", "3"])

    def test_generation_is_deterministic_and_varied(self):
        programs = [task_exits.generate(seed) for seed in range(40)]
        self.assertEqual(programs, [task_exits.generate(seed) for seed in range(40)])
        cases = "".join(program.partition("fn step(")[2] for program in programs)
        for part in (*(f", {kind}(" for kind in task_exits.WEIGHTS), "task.Policy.fail_fast", "task.request_cancel(",
                     "time.cancel_after(", "task.cancel_token(", "defer print(", *(f"defer {end}(move " for end in task_exits.ENDS.values()), "for round in", "break", "catch"):
            self.assertIn(part, cases)


if __name__ == "__main__":
    unittest.main()

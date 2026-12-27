"""Run real native task pools on each host, including Win32 without POSIX tooling."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]


class NativeTaskExecution(unittest.TestCase):
    def execute(self, fixture, threads, *flags):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "native build"
            built = subprocess.run([sys.executable, ROOT / "crank", "build", ROOT / "tests" / fixture,
                                    "--target", "native", "--threads", str(threads), "-o", output, *flags],
                                   capture_output=True, text=True, timeout=120)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            code = "".join(p.read_text(encoding="utf-8") for p in (output / ".native-cache").glob("*.c"))
            groups = re.findall(r"uni_task_group\(u_task_group_\d+, (\d+),", code)
            result = subprocess.run([output / host_target().program_name], capture_output=True,
                                    text=True, timeout=120)
            return result, groups

    def test_runtime_sequential_executor_finishes_each_task_at_spawn(self):
        for threads in (1, 2):
            with self.subTest(threads=threads):
                result, groups = self.execute("fixtures/task-runtime-sequential.crk", threads)
                self.assertEqual(result.returncode, 6, result.stderr)
                self.assertEqual(groups, ["2"])

    def test_error_order_and_owned_results_in_one_batch(self):
        # The body can fail before the middle join. The two unjoined
        # siblings are then considered in spawn order only on success.
        expected = []
        for mask in range(16):
            first = next((job for job in (2, 1, 3) if mask & (1 << (job - 1))), None)
            value = 2 if first is None else first * 10_000_000_000 + 4_000_000_000 + first
            expected.append(f"{-1 if mask & 8 else value} 0")
        for threads in (1, 2, 4):
            with self.subTest(threads=threads):
                result, groups = self.execute("pass/task-result-order.crk", threads, "--release")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected * 2)
                self.assertEqual(groups, ["3"])

    def test_release_channel_ends_share_one_pool_batch(self):
        for kind, expected in (("tasks", "2016"), ("typed", "-128"), ("blocks", "18336"),
                               ("multi", "42"), ("multi-records", "2016"), ("multi-blocks", "42")):
            with self.subTest(kind=kind):
                result, groups = self.execute(f"pass/sync-channel-{kind}.crk", 4, "--release")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected + "\n")
                self.assertEqual(groups, ["2"])

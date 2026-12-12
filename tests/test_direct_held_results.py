"""Direct Wasm keeps a let of an internal-result call in locals."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELD = ROOT / "tests" / "exit" / "held-result-order.crk"
FANOUT = ROOT / "benchmarks" / "tasks-fanout.crk"


def run(*command):
    return subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=120, cwd=ROOT)


class HeldResultTest(unittest.TestCase):
    def test_held_failures_keep_their_own_message(self):
        expected = (1, "7\nfirst failed\n")
        interpreter = run(sys.executable, ROOT / "crank", "run", HELD)
        self.assertEqual(interpreter.returncode, 1)
        self.assertTrue((interpreter.stdout + interpreter.stderr).startswith(expected[1]))
        with tempfile.TemporaryDirectory() as folder:
            for backend in ("clang", "direct"):
                out = Path(folder) / backend
                built = run(sys.executable, ROOT / "crank", "build", "-o", out, "--target", "wasm",
                            "--wasm-backend", backend, HELD)
                self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
                done = run("node", ROOT / "runtime/js/wasm-call.mjs", out, "__run")
                self.assertEqual((done.returncode, done.stdout + done.stderr), expected, backend)

    def test_task_handles_copy_nothing(self):
        done = run(sys.executable, ROOT / "tools/profiling/wasm_instruction_profile.py", "--engine", "direct",
                   "--rounds", "1000", "2000", "--json", FANOUT)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        totals = json.loads(done.stdout)["direct"]["totals"]
        self.assertEqual(totals["copy_bytes"], 0)
        self.assertEqual(totals["memory_copy"], 0)


if __name__ == "__main__":
    unittest.main()

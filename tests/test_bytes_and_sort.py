"""core:bytes and core:sort agree with simple loops on the compiled backends."""
import subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUZZ = ROOT / "tests" / "fixtures" / "bytes-and-sort-fuzz.crk"
TRAPS = ROOT / "tests" / "fixtures" / "bytes-and-sort-traps.crk"


def run(backend, path):
    return subprocess.run([sys.executable, ROOT / "crank.py", "test", "--backend", backend, path],
                          capture_output=True, text=True, timeout=600)


class BytesAndSortTests(unittest.TestCase):
    def test_compiled_backends_agree_with_the_simple_loops(self):
        for backend in ("native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                ran = run(backend, FUZZ)
                self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                self.assertIn("5/5 tests passed", ran.stdout)

    def test_every_backend_traps_outside_the_storage(self):
        ran = run("all", TRAPS)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("7/7 tests passed"), 4, ran.stdout)


if __name__ == "__main__":
    unittest.main()

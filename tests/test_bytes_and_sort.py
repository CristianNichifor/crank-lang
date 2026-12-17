"""core:bytes and core:sort agree with simple loops on every backend."""
import subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUZZ = ROOT / "tests" / "fixtures" / "bytes-and-sort-fuzz.crk"
FUZZ_SMALL = ROOT / "tests" / "fixtures" / "bytes-and-sort-fuzz-small.crk"
TRAPS = ROOT / "tests" / "fixtures" / "bytes-and-sort-traps.crk"
STABLE = ROOT / "tests" / "fixtures" / "sort-stable-order.crk"


def run(backend, path, *options):
    return subprocess.run([sys.executable, ROOT / "crank.py", "test", "--backend", backend, *options, path],
                          capture_output=True, text=True, timeout=600)


class BytesAndSortTests(unittest.TestCase):
    def test_every_backend_agrees_with_the_simple_loops(self):
        # The large file takes the interpreter a quarter of an hour.
        for backend, path, *options in (("interpreter", FUZZ_SMALL, "--steps", "10000000"),
                                        ("native", FUZZ), ("wasm", FUZZ), ("direct-wasm", FUZZ)):
            with self.subTest(backend=backend):
                ran = run(backend, path, *options)
                self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                self.assertIn("5/5 tests passed", ran.stdout)

    def test_every_backend_traps_outside_the_storage(self):
        ran = run("all", TRAPS)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("7/7 tests passed"), 4, ran.stdout)

    def test_stable_keeps_equal_keys_in_order_on_every_backend(self):
        ran = run("all", STABLE, "--steps", "10000000")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("3/3 tests passed"), 4, ran.stdout)


if __name__ == "__main__":
    unittest.main()

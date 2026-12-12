"""views.chunks walks a slice in pieces on every backend and traps on size 0."""
import subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASS = ROOT / "tests" / "pass" / "slice-chunks.crk"
OWNED = ROOT / "tests" / "pass" / "slice-chunks-owned.crk"
TRAPS = ROOT / "tests" / "fixtures" / "slice-chunks-traps.crk"


def run(path):
    return subprocess.run([sys.executable, ROOT / "crank.py", "test", "--backend", "all", path],
                          capture_output=True, text=True, timeout=600)


class SliceChunksTests(unittest.TestCase):
    def test_every_backend_walks_the_pieces(self):
        ran = run(PASS)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("8/8 tests passed"), 4, ran.stdout)

    def test_every_backend_reads_a_buffer_and_a_computed_size(self):
        ran = run(OWNED)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("2/2 tests passed"), 4, ran.stdout)

    def test_every_backend_traps_on_size_zero(self):
        ran = run(TRAPS)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("3/3 tests passed"), 4, ran.stdout)


if __name__ == "__main__":
    unittest.main()

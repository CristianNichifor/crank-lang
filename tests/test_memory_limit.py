"""--memory-limit: one live-heap-byte bound with identical outcomes on every backend."""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from resource_profile import parse_memory_limit

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
BACKENDS = ["interpreter"] + (["native", "wasm"] if shutil.which("clang") and shutil.which("node") else []) \
    + (["direct-wasm"] if shutil.which("node") else [])
# (fixture, limit) -> output; each fixture runs below, at and above its exact limit.
EXPECTED = {
    # 4080 + 16 live bytes.
    ("memory-limit.uni", "4095"): ["allocation failed", "again -1"],
    ("memory-limit.uni", "4096"): ["sum 8", "again 8"],
    ("memory-limit.uni", "4KiB"): ["sum 8", "again 8"],
    ("memory-limit.uni", "4097"): ["sum 8", "again 8"],
    ("memory-limit.uni", None): ["sum 8", "again 8"],
    # Growth peaks at 2000 + 80 + 1600 while the old slab is still live; a
    # reused larger free block is charged its request, not its capacity.
    ("memory-limit-growth.uni", "3679"): ["grow -1"],
    ("memory-limit-growth.uni", "3680"): ["grow 2000"],
    ("memory-limit-growth.uni", "3681"): ["grow 2000"],
    # Heap-backed arena budget 5000 rounds to 5008.
    ("memory-limit-arena.uni", "5007"): ["arena -1"],
    ("memory-limit-arena.uni", "5008"): ["arena 1"],
    ("memory-limit-arena.uni", "5009"): ["arena 1"],
}


def run(fixture, backend, limit):
    command = [sys.executable, str(ROOT / "uni.py"), "run", str(FIXTURES / fixture), "--backend", backend]
    if limit is not None:
        command += ["--memory-limit", limit]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, cwd=ROOT)
    lines = [line for line in result.stdout.splitlines() if not line.startswith("[")]
    return result.returncode, lines


class MemoryLimitParse(unittest.TestCase):
    def test_units(self):
        self.assertEqual(parse_memory_limit("4096"), 4096)
        self.assertEqual(parse_memory_limit("64MiB"), 64 << 20)
        self.assertEqual(parse_memory_limit("2KB"), 2000)
        self.assertEqual(parse_memory_limit("1GiB"), 1 << 30)

    def test_rejects(self):
        for text in ("", "0", "-1", "1.5MiB", "64mib", "MiB", "16EiB"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_memory_limit(text)


class MemoryLimitDifferential(unittest.TestCase):
    def test_at_below_above_on_every_backend(self):
        for (fixture, limit), expected in EXPECTED.items():
            for backend in BACKENDS:
                with self.subTest(fixture=fixture, limit=limit, backend=backend):
                    self.assertEqual(run(fixture, backend, limit), (0, expected))


if __name__ == "__main__":
    unittest.main()

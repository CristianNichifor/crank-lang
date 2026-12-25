"""applications/table_store on both Wasm backends, with Node and as a WASI module, and its unit tests on every backend."""
from pathlib import Path
import shutil
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from table_store_cases import APPLICATION, WASM, Store, crank  # noqa: E402


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class TableStoreWasmTests(Store, unittest.TestCase):
    WAYS = (*WASM, *(f"{backend}-wasi" for backend in WASM))

    def test_every_command_and_the_same_bytes_on_every_backend(self): self.every_command(*self.WAYS)

    def test_random_changes_on_direct_wasm(self):
        self.random_run(100, "direct-wasi", 4)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class TableStoreUnitTests(unittest.TestCase):
    def test_unit_tests_pass_on_every_backend(self):
        run = crank("test", "--backend", "all", "--steps", "5000000", APPLICATION / "checks.crk")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count("8/8 tests passed"), 4)


if __name__ == "__main__":
    unittest.main()

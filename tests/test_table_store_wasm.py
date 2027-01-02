"""applications/table_store on both Wasm backends, with Node and as a WASI module, and its unit tests on every backend."""
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from table_store_cases import APPLICATION, NODE_OPENS_FOLDERS, WASM, Store, crank  # noqa: E402


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class TableStoreWasmTests(Store, unittest.TestCase):
    WAYS = (*WASM, *(f"{backend}-wasi" for backend in WASM))

    def test_every_command_and_the_same_bytes_on_every_backend(self): self.every_command(*self.WAYS)

    @unittest.skipUnless(sys.platform == "linux", "needs Node directory operations")
    def test_compaction_publication_errors(self):
        probe = Path(__file__).parent / "support/publication.mjs"
        nested = self.root / "saved" / "t.db"
        nested.parent.mkdir()
        for way in WASM:
            with self.subTest(way=way):
                self.file.unlink(missing_ok=True)
                self.right("put", "t", "key", "value", way=way)
                self.file.replace(nested)
                subprocess.run(["node", probe.resolve(), self.folder / way, "table_store"],
                               cwd=self.root, check=True, timeout=60)
                nested.replace(self.file)
                self.assertEqual(self.right("dump", way=way), b"put\tt\tkey\tvalue\n")

    def test_scan_window(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                if way in WASM and not NODE_OPENS_FOLDERS:
                    # Without the optional Node directory addon the host
                    # refuses access. Both WASI variants still run the scan.
                    original = b"".join(self.window_fixture())
                    self.file.write_bytes(original)
                    for width in ("1", "4"):
                        self.assertEqual(self.run_store("scan", "t", way=way, options=("--scan-window", width)),
                                         (2, b"", "the host gives the program no file access"))
                    self.assertEqual(self.file.read_bytes(), original)
                else:
                    self.scan_window(way)

    def test_random_changes_on_direct_wasm(self):
        self.random_run(100, "direct-wasi", 4)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class TableStoreUnitTests(unittest.TestCase):
    def test_unit_tests_pass_on_every_backend(self):
        run = crank("test", "--backend", "all", "--steps", "5000000", APPLICATION / "checks.crk")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count("9/9 tests passed"), 4, run.stdout)


if __name__ == "__main__":
    unittest.main()

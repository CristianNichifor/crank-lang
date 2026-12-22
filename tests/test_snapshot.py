"""Integration with the same launcher, project selection and grants as run."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CRANK = [sys.executable, ROOT / "crank", "snapshot"]


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.entry = self.root / "main.crk"
        self.entry.write_text("fn main() { print(42) }\n")
        self.output = self.root / "snapshots/answer.snap"

    def cli(self, *args, fail=None):
        result = subprocess.run([*CRANK, *args], cwd=self.root, capture_output=True, timeout=120)
        self.assertEqual(result.returncode == 0, fail is None, (args, result.stderr))
        self.assertNotIn(b"Traceback", result.stderr)
        if fail:
            self.assertIn(fail.encode(), result.stderr)

    def test_explicit_update_and_byte_comparison(self):
        self.cli("answer", self.entry, fail="missing")
        self.cli("answer", self.entry, "--", "--update", fail="missing")
        self.cli("answer", self.entry, "--up", fail="unrecognized")
        self.assertFalse(self.output.parent.exists())
        self.cli("answer", self.entry, "--update")
        original = self.output.read_bytes()
        self.assertEqual(original.strip(), b"42")
        self.cli("answer", self.entry)
        self.output.write_bytes(original + b"\x00")
        self.cli("answer", self.entry, fail=f"byte {len(original)}")
        self.assertEqual(self.output.read_bytes(), original + b"\x00")
        self.cli("answer", self.entry, "--update")
        self.assertEqual(self.output.read_bytes(), original)

    def test_project_and_failures_leave_previous_bytes(self):
        config = self.root / "crank.toml"
        config.write_text('[permissions]\nproject = ["output"]\n')
        self.cli("answer", "--update")
        original = self.output.read_bytes()
        self.entry.write_text("fn main() -> i32 { print(99) return 7 }\n")
        self.cli("answer", "--update", fail="status 7")
        config.write_text('[permissions]\nproject = []\n')
        self.cli("answer", "--update", fail="E410")
        self.assertEqual(self.output.read_bytes(), original)

    def test_name_is_not_a_path(self):
        for name in ("../escape", "/absolute", "a\\b", "con", "answer.snap"):
            with self.subTest(name=name):
                self.cli(name, self.entry, "--update", fail="portable snapshot")
        self.assertFalse(self.output.parent.exists())

    def test_linked_directory_and_file_are_refused(self):
        other = self.root / "other"
        other.mkdir()
        try:
            self.output.parent.symlink_to(other, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self.cli("answer", self.entry, "--update", fail="refusing")
        self.output.parent.unlink()
        self.output.parent.mkdir()
        self.output.symlink_to(self.entry)
        self.cli("answer", self.entry, fail="refusing")
        self.cli("answer", self.entry, "--update", fail="refusing")
        self.assertTrue(self.output.is_symlink())

    def test_simulation_snapshot(self):
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                self.cli("simulation", ROOT / "applications/simulation/main.crk",
                         "--backend", backend, "--memory-limit", "64")

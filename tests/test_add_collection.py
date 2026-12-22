"""Offline local dependencies and transactional project edits."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.add_collection import _publish

CRANK = Path(__file__).resolve().parents[1] / "crank"


class AddCollectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.app = self.root / "app"
        self.src = self.app / "src"
        self.src.mkdir(parents=True)
        self.dep = self.root / "my library"
        self.dep.mkdir()
        self.lib = self.dep / "numbers.crk"
        self.lib.write_text("pub fn seven() -> i32 { return 7 }\n")
        self.config = self.app / "crank.toml"
        self.config.write_bytes(b'# keep\r\n[package]\r\nname = "hello"')
        self.lock = self.app / "crank.lock"

    def cli(self, *args, fail=False):
        result = subprocess.run([sys.executable, CRANK, *args], cwd=self.src, capture_output=True, text=True)
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(result.returncode == 0, not fail, output)
        return output

    def add(self, name="math", path="../../my library", *, fail=False, update=False):
        return self.cli("add", name, "--path", path, *(["--update"] if update else []), fail=fail)

    def test_round_trip(self):
        before = self.config.read_bytes()
        self.add()
        self.assertEqual(self.config.read_bytes(), before + b'\r\n[collections]\r\n"math" = "../my library"\r\n')
        self.cli("lock", "--check")
        main = self.src / "main.crk"
        main.write_text('import "math:numbers"\nfn main() -> i32 { return numbers.seven() }\n')
        self.cli("check", "main.crk")
        pinned = self.lock.read_bytes()
        self.add()
        self.assertEqual(self.lock.read_bytes(), pinned)
        self.lib.write_text("pub fn seven() -> i32 { return 8 }\n")
        self.assertIn("E802", self.cli("check", "main.crk", fail=True))
        self.assertIn("--update", self.add(fail=True))
        self.assertEqual(self.lock.read_bytes(), pinned)
        self.add(update=True)
        self.cli("lock", "--check")
        self.cli("check", "main.crk")

    def test_second_root_and_drift(self):
        self.config.write_bytes(b'[collections] # keep\r\n[package]\r\nname = "hello"')
        self.add()
        before = self.config.read_bytes()
        pinned = self.lock.read_bytes()
        other = self.root / "other"
        other.mkdir()
        (other / "foo.crk").write_text("// foo\n")
        self.add("math", other, update=True, fail=True)
        self.add("alias", fail=True)
        original = self.lib.read_bytes()
        self.lib.write_text("// changed\n")
        self.assertIn("unrelated pin", self.add("extra", other, fail=True))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.lock.read_bytes(), pinned)
        self.lib.write_bytes(original)
        self.add("extra", other)
        self.cli("lock", "--check")
        self.assertIn(b'[collections] # keep\r\n', self.config.read_bytes())

    def test_invalid_inputs_leave_no_pin(self):
        before = self.config.read_bytes()
        for name in ("bad-name", "core", "project", "vendor"):
            self.add(name, fail=True)
        for path in (".", "..", "missing", "https://example.test/lib"):
            self.add(path=path, fail=True)
        self.lib.write_text('extern "C" fn read() -> i32\n')
        self.assertIn("allow-unsafe", self.add(fail=True))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.lock.exists())

    def test_no_dangling_grant_activation(self):
        for table in ('[package]\nallow-unsafe = ["math"]', '[permissions]\nmath = ["files"]'):
            self.config.write_text(table)
            self.add(fail=True)
            self.assertEqual(self.config.read_text(), table)
            self.assertFalse(self.lock.exists())

    def test_restore_lock_after_manifest_write_failure(self):
        replace = os.replace

        def fail_manifest(src, dst):
            if dst == self.config:
                raise PermissionError("test")
            replace(src, dst)

        before = self.config.read_bytes()
        for old in (None, b"old"):
            if old:
                self.lock.write_bytes(old)
            with patch("os.replace", fail_manifest), self.assertRaises(PermissionError):
                _publish(self.config, before, b"candidate", self.lock, old, b"new")
            self.assertEqual(self.config.read_bytes(), before)
            self.assertEqual(self.lock.read_bytes() if self.lock.exists() else None, old)

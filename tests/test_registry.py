"""Publish, install, update and rebuild without a registry."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.registry import publish


CRANK = Path(__file__).resolve().parents[1] / "crank"


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "repo"
        self.lib = root / "lib"
        self.app = root / "app"
        self.app.mkdir()
        self.lib.mkdir()
        (self.lib / "crank.toml").write_text('[package]\nname = "math"\n')
        self.source = self.lib / "numbers.crk"
        self.source.write_bytes(b"pub fn value() -> i32 { return 7 }\n")
        (self.app / "crank.toml").write_bytes(b"")
        (self.app / "main.crk").write_text('import "math:numbers"\nfn main() { assert_equal(numbers.value(), 7) }\n')
        self.lock = self.app / "crank.lock"
        self.cached = self.app / ".crank-registry/math/numbers.crk"

    def cli(self, folder, *args, fail=False):
        p = subprocess.run([sys.executable, CRANK, *args], cwd=folder, text=True, capture_output=True, timeout=60)
        message = p.stdout + p.stderr
        self.assertNotIn("Traceback", message)
        self.assertEqual(p.returncode == 0, not fail, message)
        return message

    def publish(self, version="1.0.0", fail=False):
        return self.cli(self.lib, "publish", "--registry", self.repo, "--version", version,
                        "--license", "MIT", fail=fail)

    def add(self, version="^1.0.0", *args, fail=False):
        return self.cli(self.app, "add", "math", "--registry", self.repo, "--version", version, *args, fail=fail)

    def test_locked_selection_and_offline(self):
        self.publish()
        self.add()
        original = self.lock.read_bytes()
        self.assertIn(b"registry+1.0.0#MIT", original)
        self.source.write_bytes(self.source.read_bytes() + b"// next\n")
        self.publish("1.2.0")
        self.add()
        self.assertEqual(self.lock.read_bytes(), original)
        self.assertIn("--update", self.add("1.2.0", fail=True))
        self.add("^1.0.0", "--update")
        self.assertIn("registry+1.2.0#MIT", self.lock.read_text())
        self.assertEqual(self.source.read_bytes(), self.cached.read_bytes())
        shutil.rmtree(self.cached.parent)
        self.add()
        shutil.rmtree(self.repo)
        self.add()
        self.cli(self.app, "lock", "--check")
        self.cli(self.app, "run", "main.crk")
        self.cached.write_text("changed")
        self.cli(self.app, "lock", fail=True)
        self.add("^1.0.0", "--update", fail=True)

    def test_origin_and_version_conflicts_leave_project_unchanged(self):
        self.publish()
        self.add()
        extra = self.app.parent / "extra"
        extra.mkdir()
        (extra / "other.crk").write_bytes(self.source.read_bytes())
        self.cli(self.app, "add", "other", "--path", extra)

        def state():
            return {p.relative_to(self.app): p.read_bytes() for p in self.app.rglob("*") if p.is_file()}

        before = state()
        self.source.write_bytes(self.source.read_bytes() + b"// incompatible release\n")
        self.publish("2.0.0")
        self.assertIn("--update", self.add("^2.0.0", fail=True))
        self.assertEqual(state(), before)
        self.add(">=2.0.0,<2.0.0", "--update", fail=True)
        self.assertEqual(state(), before)
        self.cli(self.app, "add", "math", "--git", self.lib, "--rev", "1" * 40, "--update", fail=True)
        self.assertEqual(state(), before)
        self.cli(self.app, "add", "math", "--path", self.cached.parent, "--update", fail=True)
        self.assertEqual(state(), before)
        self.cli(self.app, "lock", "--check")

    def test_duplicate_and_modified_release(self):
        self.publish()
        self.source.write_bytes(b"// another release\n")
        self.assertIn("already published", self.publish(fail=True))
        released = self.repo / "math/1.0.0/sources/numbers.crk"
        self.assertNotEqual(released.read_bytes(), self.source.read_bytes())
        released.write_bytes(self.source.read_bytes())
        self.assertIn("digest mismatch", self.add(fail=True))
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.cached.exists())

    def test_interruption_does_not_publish(self):
        with patch.object(Path, "cwd", return_value=self.lib), patch.object(Path, "rename", side_effect=OSError):
            with self.assertRaises(OSError):
                publish(self.repo, "1.0.0", "MIT")
        self.assertEqual(list((self.repo / "math").iterdir()), [])
        self.publish()

    def test_reject_invalid_release_and_links(self):
        self.publish("../1.0.0", fail=True)
        self.assertFalse(self.repo.exists())
        try:
            os.symlink(self.source, self.lib / "link.crk")
        except OSError:
            self.skipTest("symlinks unavailable")
        self.publish(fail=True)
        self.assertFalse((self.repo / "math/1.0.0").exists())

    def test_unsafe_policy_blocks_install(self):
        self.source.write_text("fn f() { unsafe {} }\n")
        self.publish()
        self.assertIn("allow-unsafe", self.add(fail=True))
        self.assertFalse(self.cached.exists())
        self.assertFalse(self.lock.exists())

    def test_offline_reuse_requires_a_complete_license_pin(self):
        self.publish()
        self.add()
        original = self.lock.read_bytes()
        shutil.rmtree(self.repo)
        for replacement in (b"", b"#", b"#MIT#extra", b"#two licenses"):
            with self.subTest(replacement=replacement):
                damaged = original.replace(b"#MIT", replacement)
                self.lock.write_bytes(damaged)
                self.assertIn("license", self.add(fail=True))
                self.assertEqual(self.lock.read_bytes(), damaged)
                self.assertEqual(self.cached.read_bytes(), self.source.read_bytes())
        self.lock.write_bytes(original)
        self.add()

    def test_restore_refuses_relabelled_release_and_can_retry(self):
        self.publish()
        self.add()
        original = self.lock.read_bytes()
        shutil.rmtree(self.cached.parent)
        metadata = self.repo / "math/1.0.0/package.json"
        record = metadata.read_bytes()
        metadata.write_bytes(record.replace(b"MIT", b"Apache-2.0"))
        self.assertIn("metadata", self.add(fail=True))
        self.assertFalse(self.cached.parent.exists())
        self.assertEqual(self.lock.read_bytes(), original)
        metadata.write_bytes(record)
        self.add()
        self.assertEqual(self.cached.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.lock.read_bytes(), original)

    def test_staging_debris_and_malformed_release_record(self):
        self.publish()
        (self.repo / "math/.stage-interrupted/release/sources").mkdir(parents=True)
        record = self.repo / "math/1.0.0/package.json"
        original = record.read_bytes()
        for damaged in (b"[" * 2000, b"{}", original.replace(b"MIT", b"MIT OR Other")):
            with self.subTest(prefix=damaged[:20]):
                record.write_bytes(damaged)
                self.add(fail=True)
                self.assertFalse(self.lock.exists())
                self.assertFalse(self.cached.exists())
        record.write_bytes(original)
        self.add()
        self.cli(self.app, "lock", "--check")

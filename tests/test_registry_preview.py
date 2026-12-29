"""Registry previews select and verify the same release as a real local add."""
from contextlib import chdir, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import bytes_digest, compiler_identity, lock_command, read_lock
from crank_lang.tooling import registry

CRANK = Path(__file__).resolve().parents[1] / "crank"


class RegistryPreviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.root / "shared releases"
        self.lib = self.root / "library"
        self.app = self.root / "client"
        self.app.mkdir()
        self.lib.mkdir()
        self.source = self.lib / "numbers.crk"
        self.source.write_bytes(b"pub fn value() -> i32 { return 7 }\n")
        (self.lib / "crank.toml").write_text('[package]\nname = "math"\n')
        self.config = self.app / "crank.toml"
        self.config.write_bytes(b"# keep formatting\r\n")
        self.lock = self.app / "crank.lock"
        self.cache = self.app / ".crank-registry/math"
        self.publish("1.0.0")

    def publish(self, version, license_id="MIT"):
        with chdir(self.lib), redirect_stdout(io.StringIO()):
            registry.publish(self.store, version, license_id)

    def state(self):
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def preview(self, *args, error=None):
        before = self.state()
        run = subprocess.run([sys.executable, CRANK, "add", "math", "--registry", self.store,
                              "--version", "^1.0.0", "--dry-run", "--json", *args],
                             cwd=self.app, capture_output=True, timeout=30)
        self.assertEqual(self.state(), before)
        self.assertEqual((run.returncode, run.stderr), (int(error is not None), b""), run.stdout)
        report = json.loads(run.stdout)
        self.assertEqual((report["schema"], report["schema_version"]), ("crank.add.preview", 1))
        self.assertEqual(report["ok"], error is None, report)
        if error:
            self.assertEqual(report["status"], "error")
            self.assertIn(error, " ".join(report["diagnostics"]))
        return report

    def apply_plan(self, report, *, update=False):
        with chdir(self.app), redirect_stdout(io.StringIO()):
            registry.add_registry("math", self.store, "^1.0.0", update=update)
        pin = read_lock(self.lock)["math"]
        self.assertEqual((pin["origin"], pin["tree"]), (report["origin"], report["tree"]))
        self.assertEqual(report["manifest"]["after"], bytes_digest(self.config.read_bytes()))
        self.assertEqual(report["lock"]["after"], bytes_digest(self.lock.read_bytes()))
        self.assertEqual(pin["path"], ".crank-registry/math")

    def test_preview_refuses_files_at_either_cache_directory(self):
        self.cache.parent.write_bytes(b"keep")
        self.preview(error=".crank-registry must be a directory")
        self.cache.parent.unlink()
        self.cache.parent.mkdir()
        self.cache.write_bytes(b"keep")
        self.preview(error=".crank-registry/math must be a directory")

    def test_empty_release_leaves_no_cache_on_preview_or_install(self):
        (self.store / "math/1.0.0/sources/numbers.crk").unlink()
        plan = self.preview(error="no Crank sources")
        with chdir(self.app), self.assertRaises(ValueError) as refusal:
            registry.add_registry("math", self.store, "^1.0.0")
        self.assertEqual(plan["diagnostics"], [str(refusal.exception)])
        self.assertFalse(self.cache.parent.exists())
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.config.read_bytes(), b"# keep formatting\r\n")

    def test_select_reuse_and_explicit_replacement(self):
        plan = self.preview()
        self.assertEqual((plan["status"], plan["cache"], plan["origin"]),
                         ("changed", "install", "registry+1.0.0#MIT"))
        self.assertIsNone(plan["previous_origin"])
        self.assertFalse(self.cache.parent.exists())
        self.apply_plan(plan)
        self.source.write_bytes(self.source.read_bytes().replace(b"7", b"8"))
        self.publish("1.10.0", "Apache-2.0")
        self.publish("1.2.0")
        self.publish("2.0.0")
        same = self.preview()
        self.assertEqual((same["status"], same["cache"], same["origin"]), ("current", "reuse", plan["origin"]))
        update = self.preview("--update")
        self.assertEqual((update["cache"], update["origin"]), ("replace", "registry+1.10.0#Apache-2.0"))
        self.assertEqual(update["previous_origin"], plan["origin"])
        self.assertEqual(update["previous_tree"], plan["tree"])
        change, = update["changes"]
        self.assertEqual(change["path"], "numbers.crk")
        self.assertEqual(change["after"], bytes_digest(self.source.read_bytes()))
        self.apply_plan(update, update=True)
        self.store.rename(self.root / "offline")
        self.assertEqual(self.preview()["cache"], "reuse")

    def test_offline_cache_reuse_never_resolves_the_registry(self):
        self.apply_plan(self.preview())
        before = self.state()
        resolve = Path.resolve

        def offline(path, *args, **kwargs):
            if path == self.store or self.store in path.parents:
                raise OSError("registry unavailable")
            return resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", offline), chdir(self.app), redirect_stdout(io.StringIO()):
            plan = registry.add_registry("math", self.store, "^1.0.0", preview=True)
            self.assertEqual((plan["cache"], plan["status"]), ("reuse", "current"))
            self.assertEqual(registry.add_registry("math", self.store, "^1.0.0"), 0)
            with self.assertRaisesRegex(ValueError, "locked version conflicts"):
                registry.add_registry("math", self.store, "^2.0.0", preview=True)
            with self.assertRaisesRegex(OSError, "registry unavailable"):
                registry.add_registry("math", self.store, "^1.0.0", update=True, preview=True)
        self.assertEqual(self.state(), before)

    def test_offline_recovery_preserves_edits_and_replays_the_locked_version(self):
        self.apply_plan(self.preview())
        original = self.config.read_bytes(), self.lock.read_bytes()
        self.publish("1.1.0")
        offline = self.store.rename(self.root / "offline")
        edited = self.cache / "numbers.crk"
        edited.write_bytes(b"// keep this edit")
        command = "crank add math --registry DIRECTORY --version 1.0.0"
        report = self.preview(error=command)
        self.assertIn("moving .crank-registry/math outside the project", report["diagnostics"][0])
        with chdir(self.app), self.assertRaises(ValueError) as damaged:
            registry.add_registry("math", self.store, "^1.0.0")
        self.assertEqual(report["diagnostics"], [str(damaged.exception)])
        saved = self.cache.rename(self.root / "local edits")
        report = self.preview(error=command)
        self.assertIn("Cannot restore .crank-registry/math", report["diagnostics"][0])
        with chdir(self.app), self.assertRaises(OSError) as missing:
            registry.add_registry("math", self.store, "^1.0.0")
        self.assertIn(command, str(missing.exception))
        self.assertFalse(self.cache.exists())
        self.assertEqual((self.config.read_bytes(), self.lock.read_bytes()), original)
        with chdir(self.app), redirect_stdout(io.StringIO()):
            registry.add_registry("math", offline, "1.0.0")
        self.assertEqual((saved / "numbers.crk").read_bytes(), b"// keep this edit")
        self.assertEqual(edited.read_bytes(), self.source.read_bytes())
        self.assertEqual((self.config.read_bytes(), self.lock.read_bytes()), original)

    def test_origin_only_change_is_visible_in_the_diff(self):
        self.apply_plan(self.preview())
        self.publish("1.1.0")
        plan = self.preview("--update", "--diff")
        self.assertEqual(plan["changes"], [])
        self.assertIn('-origin = "registry+1.0.0#MIT"', plan["diff"])
        self.assertIn('+origin = "registry+1.1.0#MIT"', plan["diff"])
        self.assertNotIn("+++ b/crank.toml", plan["diff"])

    def test_restore_checks_metadata_and_locked_tree_without_creating_cache(self):
        self.apply_plan(self.preview())
        shutil.rmtree(self.cache.parent)
        plan = self.preview()
        self.assertEqual((plan["status"], plan["cache"], plan["changes"]), ("changed", "restore", []))
        self.assertFalse(plan["lock"]["changed"])
        self.assertFalse(plan["manifest"]["changed"])
        record = self.store / "math/1.0.0/package.json"
        record.write_bytes(record.read_bytes().replace(b"MIT", b"BSD"))
        self.preview(error="metadata")
        # A self-consistent replacement at the same version still differs from the lock.
        self.store.rename(self.root / "original")
        self.source.write_bytes(b"// replaced\n")
        self.publish("1.0.0")
        mismatch = self.preview(error="differs from crank.lock")
        self.assertNotIn("moving", mismatch["diagnostics"][0])

    def test_restore_after_compiler_change_preserves_lock_until_explicit_refresh(self):
        self.apply_plan(self.preview())
        original = self.lock.read_bytes()
        stale = original.replace(compiler_identity().encode(), b"old compiler")
        self.lock.write_bytes(stale)
        # Reusing a present cache cannot claim a current compiler pin.
        self.preview(error="compiler pin changed")
        shutil.rmtree(self.cache.parent)
        messages = []
        self.assertEqual(lock_command(self.app, check=True, out=messages.append), 2)
        self.assertIn("crank add math", messages[-1])
        self.publish("1.1.0")
        self.preview("--update", error="compiler pin changed")
        plan = self.preview("--diff")
        self.assertEqual((plan["cache"], plan["diff"], plan["changes"]), ("restore", "", []))
        self.assertIn("crank lock --check", plan["diagnostics"][0])
        self.assertFalse(plan["lock"]["changed"])
        self.apply_plan(plan)
        self.assertEqual(self.lock.read_bytes(), stale)
        self.assertEqual(lock_command(self.app, check=True, out=messages.append), 1)
        self.assertEqual(lock_command(self.app, out=messages.append), 0)
        self.assertEqual(self.lock.read_bytes(), original)
        self.assertEqual(lock_command(self.app, check=True, out=messages.append), 0)

    def test_refuses_unverified_release_and_damaged_cache(self):
        self.apply_plan(self.preview())
        self.publish("1.1.0")
        (self.store / "math/1.1.0/sources/numbers.crk").write_bytes(b"// changed\n")
        self.preview("--update", error="digest mismatch")
        (self.cache / "numbers.crk").write_bytes(b"// local edit\n")
        self.preview(error="differs from crank.lock")
        self.preview("--update", error="differs from crank.lock")

    def test_remote_spellings_are_refused_before_lookup_without_echoing_credentials(self):
        for location in ("https://user:secret@example.invalid/lib", "//secret/share", r"\\secret\share"):
            with self.subTest(location=location), patch.object(Path, "resolve", side_effect=AssertionError):
                with self.assertRaisesRegex(ValueError, "local directory") as caught:
                    registry.add_registry("math", location, "1.0.0", preview=True)
                self.assertNotIn("secret", str(caught.exception))

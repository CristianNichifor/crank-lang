"""Offline local dependencies and transactional project edits."""
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import bytes_digest
from crank_lang.tooling.add_collection import _preview, _publish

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

    def preview(self, *args, fail=False):
        result = subprocess.run([sys.executable, CRANK, "add", "math", "--json", *args],
                                cwd=self.src, capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stderr), (int(fail), ""), result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual((data["schema"], data["schema_version"]), ("crank.add.preview", 1))
        self.assertEqual(data["ok"], not fail)
        return data

    def test_preview_matches_publication_and_repeat(self):
        before = self.config.read_bytes()
        args = ("--path", "../../my library", "--dry-run")
        plan = self.preview(*args)
        self.assertEqual(plan["status"], "changed")
        self.assertIsNone(plan["lock"]["before"])
        self.assertNotIn("diff", plan)
        self.assertIsNone(plan["previous_tree"])
        self.assertEqual(plan["manifest"]["before"], bytes_digest(before))
        change, = plan["changes"]
        self.assertEqual(change, dict(kind="source", path="numbers.crk", before=None,
                                     after=bytes_digest(self.lib.read_bytes())))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.lock.exists())
        self.assertIn(plan["tree"], self.add())
        self.assertEqual(plan["manifest"]["after"], bytes_digest(self.config.read_bytes()))
        self.assertEqual(plan["lock"]["after"], bytes_digest(self.lock.read_bytes()))
        repeat = self.preview(*args)
        self.assertEqual(repeat["status"], "current")
        self.assertEqual(repeat["changes"], [])
        self.assertEqual(repeat["previous_tree"], plan["tree"])
        self.assertFalse(repeat["lock"]["changed"])
        self.assertFalse(repeat["manifest"]["changed"])

    def test_diff_describes_both_edits_and_preserves_line_endings(self):
        before = self.config.read_bytes()
        args = ("--path", "../../my library", "--diff")
        self.assertIn("--diff requires --dry-run", self.cli("add", "math", *args, fail=True))
        patch = self.preview(*args, "--dry-run")["diff"]
        self.assertIn("--- a/crank.toml\n+++ b/crank.toml\n", patch)
        self.assertIn('-name = "hello"\n\\ No newline at end of file\n+name = "hello"\r\n', patch)
        self.assertIn('+"math" = "../my library"\r\n', patch)
        self.assertIn("--- /dev/null\n+++ b/crank.lock\n", patch)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.lock.exists())
        self.add()
        added = patch.split("+++ b/crank.lock\n")[1].split("\n", 1)[1]
        self.assertEqual("".join(line[1:] for line in added.splitlines(True)).encode(), self.lock.read_bytes())
        self.assertEqual(self.preview(*args, "--dry-run")["diff"], "")
        self.lib.write_bytes(self.lib.read_bytes() + b"\n")
        output = self.cli("add", "math", *args, "--dry-run", "--update")
        self.assertIn("--- a/crank.lock\n+++ b/crank.lock", output)
        self.assertNotIn("+++ b/crank.toml", output)
        self.assertIn('+  ["numbers.crk", "' + bytes_digest(self.lib.read_bytes()), output)

    def test_preview_update_preserves_every_pin(self):
        (self.dep / "removed.crk").touch()
        self.add()
        old = self.config.read_bytes(), self.lock.read_bytes()
        (self.dep / "removed.crk").unlink()
        (self.dep / "extra.crk").touch()
        self.lib.write_bytes(self.lib.read_bytes() + b"\n")
        args = ("--path", "../../my library", "--dry-run")
        self.assertIn("--update", self.preview(*args, fail=True)["diagnostics"][0])
        plan = self.preview(*args, "--update")
        added, modified, removed = plan["changes"]
        self.assertEqual([x["path"] for x in plan["changes"]], ["extra.crk", "numbers.crk", "removed.crk"])
        self.assertIsNone(added["before"])
        self.assertIsNone(removed["after"])
        self.assertNotEqual(modified["before"], modified["after"])
        self.assertFalse(plan["manifest"]["changed"])
        self.assertTrue(plan["lock"]["changed"])
        text = self.cli("add", "math", *args, "--update")
        for action in ("add extra.crk", "update numbers.crk", "remove removed.crk"):
            self.assertIn(action, text)
        self.assertEqual(old, (self.config.read_bytes(), self.lock.read_bytes()))
        self.add(update=True)
        self.assertEqual(plan["lock"]["after"], bytes_digest(self.lock.read_bytes()))

    def test_preview_does_not_stage_and_rejects_unrelated_drift(self):
        with chdir(self.src), patch("crank_lang.tooling.add_collection.TemporaryDirectory",
                                    side_effect=AssertionError("unexpected staging")):
            plan = _preview("math", str(self.dep), False)
            self.assertTrue(plan["lock"]["changed"])
        self.add()
        old = self.config.read_bytes(), self.lock.read_bytes()
        self.lib.write_bytes(self.lib.read_bytes() + b"\n")
        other = self.root / "other"
        other.mkdir()
        (other / "foo.crk").touch()
        with chdir(self.src), self.assertRaisesRegex(ValueError, "unrelated pin math"):
            _preview("other", str(other), False)
        self.assertEqual(old, (self.config.read_bytes(), self.lock.read_bytes()))

    def test_preview_reports_only_approved_c_inputs(self):
        manifest = self.dep / "c-inputs.toml"
        manifest.write_bytes((CRANK.parent / "libraries/sqlite/c-inputs.toml").read_bytes())
        args = ("--path", "../../my library", "--dry-run")
        self.assertIn("allow-c", self.preview(*args, fail=True)["diagnostics"][0])
        policy = b'[package]\nallow-c = ["math"]\n[collections]\nmath = "../my library"\n'
        self.config.write_bytes(policy)
        plan = self.preview(*args)
        self.assertFalse(plan["manifest"]["changed"])
        source, c_input = plan["changes"]
        self.assertEqual(source["kind"], "source")
        self.assertEqual(c_input, dict(kind="c_input", path="c-inputs.toml", before=None,
                                     after=bytes_digest(manifest.read_bytes())))
        self.assertEqual(self.config.read_bytes(), policy)
        self.assertFalse(self.lock.exists())

    def test_preview_requires_source_identity_and_explicit_dry_run(self):
        before = self.config.read_bytes()
        for args, required in ((("--git", "missing", "--dry-run"), "--rev"),
                               (("--registry", "missing", "--dry-run"), "--version"),
                               (("--path", "../../my library"), "--dry-run")):
            data = self.preview(*args, fail=True)
            self.assertEqual(data["status"], "error")
            self.assertIn(required, data["diagnostics"][0])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.app / ".crank-git").exists())
        self.assertFalse((self.app / ".crank-registry").exists())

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

    def test_unchanged_local_pin_preserves_descriptive_origin(self):
        self.add()
        noted = self.lock.read_bytes().replace(b"tree =", b'origin = "manual copy"\ntree =')
        self.lock.write_bytes(noted)
        self.add()
        self.assertEqual(self.lock.read_bytes(), noted)
        self.cli("lock", "--check")

    def test_update_cannot_rebind_pin_after_manifest_edit(self):
        self.add()
        moved = self.root / "other"
        moved.mkdir()
        (moved / self.lib.name).write_bytes(self.lib.read_bytes())
        self.config.write_bytes(self.config.read_bytes().replace(b"my library", b"other"))
        before = self.config.read_bytes(), self.lock.read_bytes()
        self.assertIn("pinned directory", self.add(path=moved, update=True, fail=True))
        self.assertEqual((self.config.read_bytes(), self.lock.read_bytes()), before)

    def test_existing_named_roots_cannot_overlap_on_update(self):
        child = self.dep / "child"
        child.mkdir()
        (child / "part.crk").write_bytes(self.lib.read_bytes())
        self.config.write_text('[collections]\nmath = "../my library"\npart = "../my library/child"\n')
        self.cli("lock")
        before = self.config.read_bytes(), self.lock.read_bytes()
        self.lib.write_text("// changed outer file\n")
        for name, root in (("math", self.dep), ("part", child)):
            with self.subTest(name=name):
                self.assertIn("overlaps collection", self.add(name, root, update=True, fail=True))
                self.assertEqual((self.config.read_bytes(), self.lock.read_bytes()), before)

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

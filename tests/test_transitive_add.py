"""Transitive local edits verify the proposed manifest without publishing a partial graph."""
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import lockfile
from crank_lang.tooling.add_collection import _preview, add_command
from crank_lang.tooling.git_collection import add_git
from crank_lang.tooling.registry import add_registry, publish


class TransitiveAdd(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.app = self.root / "app"
        self.app.mkdir()
        self.enterContext(chdir(self.app))
        self.enterContext(redirect_stdout(StringIO()))
        self.config = self.app / "crank.toml"
        self.lock = self.app / "crank.lock"
        self.config.write_text('[resolution]\ntransitive = true\n[permissions]\n[collections]\nparser = "../parser"\n')
        for name in ("parser", "tokens", "other", "extra"):
            root = self.root / name
            root.mkdir()
            (root / "value.crk").write_text("pub fn value() -> i32 { return 1 }\n")
        (self.root / "parser/crank.toml").write_text('[collections]\ntokens = "../tokens"\n')
        self.assertEqual(lockfile.lock_command(self.app), 0)

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None for p in self.root.rglob("*")}

    def test_local_add_to_shared_graph_and_update_preserve_other_pins(self):
        (self.root / "other/crank.toml").write_text('[collections]\ntokens = "../tokens"\n')
        original = lockfile.read_lock(self.lock)
        before = self.snapshot()
        preview = _preview("other", "../other", False)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(add_command("other", "../other"), 0)
        self.assertEqual(lockfile.bytes_digest(self.config.read_bytes()), preview["manifest"]["after"])
        self.assertEqual(lockfile.bytes_digest(self.lock.read_bytes()), preview["lock"]["after"])
        self.assertEqual(lockfile.lock_command(self.app, check=True), 0)
        (self.root / "other/value.crk").write_text("pub fn value() -> i32 { return 2 }\n")
        self.assertEqual(add_command("other", "../other", update=True), 0)
        current = lockfile.read_lock(self.lock)
        self.assertEqual(set(current), {"parser", "tokens", "other"})
        self.assertEqual({name: current[name] for name in original}, original)
        self.assertEqual(lockfile.lock_command(self.app, check=True), 0)

    def test_candidate_conflict_missing_and_additional_name_do_not_write(self):
        for name, folder, message in (("tokens", "extra", "tokens"), ("extra", "missing", "missing"),
                                      ("extra", "extra", "other transitive roots")):
            with self.subTest(name=name, folder=folder):
                (self.root / "other/crank.toml").write_text(f'[collections]\n{name} = "../{folder}"\n')
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, message):
                    _preview("other", "../other", False)
                with self.assertRaisesRegex(ValueError, message):
                    add_command("other", "../other")
                self.assertEqual(self.snapshot(), before)

    def test_first_indirect_root_needs_entry_permissions_before_any_write(self):
        self.config.write_text("[resolution]\ntransitive = true\n")
        self.lock.unlink()
        (self.root / "parser/crank.toml").write_text('[collections]\ntokens = "../tokens"\n[permissions]\n')
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "entry .*permissions"):
            add_command("parser", "../parser")
        self.assertEqual(self.snapshot(), before)

    def test_explicit_direct_resolution_still_ignores_nested_manifests(self):
        self.config.write_text("[resolution]\ntransitive = false\n")
        self.lock.unlink()
        self.assertEqual(add_command("parser", "../parser"), 0)
        self.assertEqual(set(lockfile.read_lock(self.lock)), {"parser"})

    def test_indirect_updates_require_review_of_declaring_manifest(self):
        before = self.snapshot()
        for update in (False, True):
            with self.assertRaisesRegex(ValueError, "tokens is indirect"):
                add_command("tokens", "../tokens", update=update)
        self.assertEqual(self.snapshot(), before)

    def test_snapshots_refused_before_staging_or_reading_the_registry(self):
        before = self.snapshot()
        with patch("crank_lang.tooling.git_collection._snapshot") as snapshot:
            for preview in (True, False):
                with self.assertRaisesRegex(ValueError, "require direct resolution"):
                    add_git("other", "../absent", "a" * 40, preview=preview)
                with self.assertRaisesRegex(ValueError, "require direct resolution"):
                    add_registry("other", "../absent", "1.0.0", preview=preview)
            snapshot.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_invalid_resolution_cannot_publish(self):
        self.config.write_text('[package]\nname = "app"\n[resolution]\ntransitive = "true"\n')
        (self.app / "main.crk").write_text("fn main() {}\n")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "transitive"):
            publish("../registry", "1.0.0", "MIT")
        self.assertEqual(self.snapshot(), before)

"""Git package previews use the committed snapshot without publishing it."""
from contextlib import chdir, redirect_stdout
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import bytes_digest, lock_command
from crank_lang.tooling import add_collection, git_collection, registry

REMOTE = "https://example.invalid/rates"
LOCAL = "../local repository"
REV = "1" * 40
NEXT = "2" * 40
SOURCE = (Path(__file__).resolve().parents[1] / "applications/package_client/rates/shipping.crk").read_bytes()


class GitPreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.app = Path(tmp).resolve() / "client"
        self.app.mkdir()
        self.enterContext(chdir(self.app))
        self.config = self.app / "crank.toml"
        self.config.write_bytes(b'[package]\r\nname = "client"\r\n')
        self.lock = self.app / "crank.lock"
        self.cached = self.app / ".crank-git/rates/shipping.crk"
        self.snapshot = self.enterContext(patch.object(git_collection, "_snapshot", side_effect=self.materialize))

    def materialize(self, url, rev, repo, stage):
        self.assertTrue(repo.is_dir())
        (stage / "shipping.crk").write_bytes(SOURCE if rev == REV else SOURCE + b"\n")

    def state(self):
        return {p.relative_to(self.app): p.read_bytes() if p.is_file() else None for p in self.app.rglob("*")}

    def preview(self, url=LOCAL, rev=REV, update=False, error=None):
        args = SimpleNamespace(name="rates", git=url, rev=rev, dry_run=True, json=True, version=None,
                               registry=None, path=None, update=update)
        before = self.state()
        with redirect_stdout(io.StringIO()) as out, patch.object(add_collection, "_publish") as publish:
            code = add_collection.preview_command(args)
            publish.assert_not_called()
        report = json.loads(out.getvalue())
        self.assertEqual(self.state(), before)
        self.assertEqual(code, int(error is not None), report)
        if error:
            self.assertIn(error, report["diagnostics"][0])
            self.assertFalse(report["ok"])
        return report

    def install(self, url=LOCAL, rev=REV, update=False):
        with redirect_stdout(io.StringIO()):
            git_collection.add_git("rates", url, rev, update=update)

    def test_file_blocking_the_cache_is_reported_before_snapshot(self):
        cache = self.cached.parent.parent
        cache.write_bytes(b"keep")
        self.preview(error=".crank-git must be a directory")
        with self.assertRaisesRegex(ValueError, "must be a directory"):
            self.install()
        self.snapshot.assert_not_called()
        self.assertEqual(cache.read_bytes(), b"keep")

    def test_empty_snapshot_does_not_leave_a_cache_or_remove_an_existing_one(self):
        cache = self.cached.parent.parent
        self.snapshot.side_effect = lambda *args: None
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    cache.mkdir(exist_ok=True)
                before = self.state()
                plan = self.preview(error="no Crank sources")
                with self.assertRaises(ValueError) as refusal:
                    self.install()
                self.assertEqual(plan["diagnostics"], [str(refusal.exception)])
                self.assertEqual(self.state(), before)

    def test_failed_install_keeps_another_entry_added_during_staging(self):
        sibling = self.cached.parent.parent / "other"

        def fail(*args):
            sibling.mkdir()
            raise ValueError("unavailable commit")

        self.snapshot.side_effect = fail
        with self.assertRaisesRegex(ValueError, "unavailable commit"):
            self.install()
        self.assertTrue(sibling.is_dir())

    def test_preview_commit_and_update_match_published_bytes(self):
        first = self.preview()
        self.assertEqual(first["cache"], "install")
        self.assertEqual(first["origin"], f"git+local#{REV}")
        self.assertNotIn(LOCAL, json.dumps(first))
        stage = self.snapshot.call_args.args[-1]
        self.assertFalse(stage.is_relative_to(self.app))
        self.assertFalse(stage.exists())
        self.install()
        self.assertEqual(first["manifest"]["after"], bytes_digest(self.config.read_bytes()))
        self.assertEqual(first["lock"]["after"], bytes_digest(self.lock.read_bytes()))
        self.preview(rev=NEXT, error="--update")
        plan = self.preview(rev=NEXT, update=True)
        self.assertEqual(plan["cache"], "replace")
        self.assertEqual(plan["previous_origin"], first["origin"])
        self.assertEqual(plan["previous_tree"], first["tree"])
        self.assertEqual(plan["changes"][0]["before"], bytes_digest(self.cached.read_bytes()))
        self.install(rev=NEXT, update=True)
        self.assertEqual(plan["changes"][0]["after"], bytes_digest(self.cached.read_bytes()))
        self.assertEqual(plan["lock"]["after"], bytes_digest(self.lock.read_bytes()))

    def test_restore_requires_matching_source_contents_and_declared_location(self):
        self.install()
        with self.config.open("ab") as config:
            config.write(b"\n[permissions]\nrates = []\n")
        self.cached.parent.rename(self.app / "moved")
        plan = self.preview()
        self.assertEqual((plan["cache"], plan["status"]), ("restore", "changed"))
        self.assertFalse(plan["lock"]["changed"])
        self.assertEqual(plan["changes"], [])
        self.snapshot.side_effect = lambda *a: (a[-1] / "shipping.crk").write_bytes(b"changed")
        self.preview(error="cache differs")
        self.snapshot.side_effect = self.materialize
        self.config.write_bytes(self.config.read_bytes().replace(b".crank-git/rates", b"moved"))
        self.preview(error="already names")

    def lose_two_caches(self):
        self.install()
        library = self.app.parent / "library"
        library.mkdir()
        (library / "crank.toml").write_text('[package]\nname = "prices"\n')
        (library / "prices.crk").write_bytes(SOURCE)
        store = self.app.parent / "releases"
        with redirect_stdout(io.StringIO()):
            with chdir(library):
                registry.publish(store, "1.0.0", "MIT")
            registry.add_registry("prices", store, "1.0.0")
        for cache in (".crank-git", ".crank-registry"):
            (self.app / cache).rename(self.app.parent / cache)
        return store

    def test_restore_git_then_registry_preserves_exact_project_bytes(self):
        store = self.lose_two_caches()
        config = self.config.read_bytes()
        lock = self.lock.read_bytes() + b"# local note\n"
        self.lock.write_bytes(lock)
        plan = self.preview()
        self.assertEqual((plan["cache"], plan["lock"]["changed"]), ("restore", False))
        self.install()
        self.assertEqual(self.cached.read_bytes(), SOURCE)
        self.assertFalse((self.app / ".crank-registry").exists())
        self.assertEqual(self.lock.read_bytes(), lock)
        self.assertEqual(self.preview()["cache"], "reuse")
        messages = []
        self.assertEqual(lock_command(self.app, check=True, out=messages.append), 2)
        self.assertIn("prices root is not a directory", messages[0])
        reports = []
        self.assertEqual(lock_command(self.app, check=True, as_json=True, out=reports.append), 2)
        self.assertEqual(json.loads(reports[0])["pending_caches"], plan["pending_caches"])
        with redirect_stdout(io.StringIO()):
            registry.add_registry("prices", store, "1.0.0")
        self.assertEqual((self.app / ".crank-registry/prices/prices.crk").read_bytes(), SOURCE)
        self.assertEqual((self.config.read_bytes(), self.lock.read_bytes()), (config, lock))

    def test_compiler_change_does_not_block_repair_of_multiple_missing_caches(self):
        store = self.lose_two_caches()
        lock = self.lock.read_bytes()
        with patch("crank_lang.frontend.lockfile.compiler_identity", return_value="new compiler"):
            plan = self.preview()
            self.assertEqual([item["name"] for item in plan["pending_caches"]], ["prices"])
            self.assertIn("crank lock --check", plan["diagnostics"][0])
            self.install()
            self.assertEqual(self.lock.read_bytes(), lock)
            with redirect_stdout(io.StringIO()) as out:
                registry.add_registry("prices", store, "1.0.0")
            self.assertIn("crank lock --check", out.getvalue())
            self.assertEqual(self.lock.read_bytes(), lock)
            self.assertEqual(lock_command(self.app, check=True, out=lambda line: None), 1)
        self.assertEqual(lock_command(self.app, check=True, out=lambda line: None), 0)

    def test_preview_lists_remaining_caches_on_restore_reuse_and_completion(self):
        with redirect_stdout(io.StringIO()):
            git_collection.add_git("taxes", REMOTE, NEXT)
        store = self.lose_two_caches()
        pending = [dict(name="prices", kind="registry", revision="1.0.0"),
                   dict(name="taxes", kind="git", revision=NEXT)]
        plan = self.preview()
        self.assertEqual((plan["cache"], plan["pending_caches"]), ("restore", pending))
        self.assertNotIn(REMOTE, json.dumps(plan))
        with redirect_stdout(io.StringIO()) as restored:
            git_collection.add_git("rates", LOCAL, REV)
        self.snapshot.reset_mock()
        reuse = self.preview()
        self.assertEqual((reuse["status"], reuse["pending_caches"]), ("current", pending))
        self.assertEqual((reuse["changes"], reuse["diagnostics"]), ([], []))
        args = SimpleNamespace(name="rates", git=LOCAL, rev=REV, dry_run=True, json=False,
                               version=None, registry=None, path=None, update=False, diff=True)
        before = self.state()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(add_collection.preview_command(args), 0)
        self.assertEqual(self.state(), before)
        self.assertEqual(out.getvalue().splitlines()[-2:], [
            "  Still missing prices. Restore with crank add prices --registry DIRECTORY --version 1.0.0",
            f"  Still missing taxes. Restore with crank add taxes --git REPOSITORY --rev {NEXT}",
        ])
        self.assertNotIn(REMOTE, out.getvalue())
        hints = out.getvalue().splitlines()[-2:]
        with redirect_stdout(io.StringIO()) as reused:
            git_collection.add_git("rates", LOCAL, REV)
        for actual in (restored, reused):
            self.assertEqual(actual.getvalue().splitlines()[1:], hints)
        with redirect_stdout(io.StringIO()) as remaining:
            registry.add_registry("prices", store, "1.0.0")
        self.assertEqual([line for line in remaining.getvalue().splitlines() if "Still missing" in line], hints[1:])
        plan = registry.add_registry("prices", store, "1.0.0", preview=True)
        self.assertEqual(plan["pending_caches"], pending[1:])
        self.snapshot.assert_not_called()
        (self.app.parent / ".crank-git/taxes").rename(self.app / ".crank-git/taxes")
        self.assertEqual(self.preview()["pending_caches"], [])
        with redirect_stdout(io.StringIO()) as complete:
            git_collection.add_git("rates", LOCAL, REV)
        self.assertNotIn("Still missing", complete.getvalue())

    def test_restore_registry_first_but_refuse_a_different_commit_or_changed_sibling(self):
        store = self.lose_two_caches()
        before = self.state()
        self.preview(rev=NEXT, update=True, error="prices root is not a directory")
        with self.assertRaisesRegex(ValueError, "prices root is not a directory"):
            self.install(rev=NEXT, update=True)
        self.assertEqual(self.state(), before)
        plan = registry.add_registry("prices", store, "1.0.0", preview=True)
        self.assertEqual((plan["cache"], plan["lock"]["changed"]), ("restore", False))
        with redirect_stdout(io.StringIO()):
            registry.add_registry("prices", store, "1.0.0")
        self.assertFalse((self.app / ".crank-git").exists())
        (self.app / ".crank-registry/prices/prices.crk").write_bytes(SOURCE + b"\n")
        self.preview(error="unrelated pin prices")

    def test_restore_still_requires_local_roots_and_exact_cache_locations(self):
        self.lose_two_caches()
        config = self.config.read_bytes()
        self.config.write_bytes(config.replace(b".crank-registry/prices", b"elsewhere"))
        self.preview(error="prices root is not a directory")
        self.config.write_bytes(config + b'local = "../missing"\n')
        self.preview(error="local root is not a directory")
        self.config.write_bytes(config)
        lock = self.lock.read_bytes()
        self.lock.write_bytes(lock.replace(b"registry+1.0.0#MIT", b"registry+unknown"))
        self.preview(error="prices root is not a directory")
        self.lock.write_bytes(lock)
        (self.app / ".crank-registry").mkdir()
        (self.app / ".crank-registry/prices").write_bytes(b"keep")
        self.preview(error="prices root is not a directory")

    def test_restore_cannot_defer_a_registry_pin_that_add_cannot_read(self):
        store = self.lose_two_caches()
        lock = self.lock.read_bytes()
        for bad in (b"01.0.0#MIT", b"18446744073709551616.0.0#MIT", b"1.0.0#-MIT", b"1.0.0#" + b"M" * 101):
            with self.subTest(bad=bad):
                self.lock.write_bytes(lock.replace(b"1.0.0#MIT", bad))
                before = self.state()
                with self.assertRaises(ValueError):
                    registry.add_registry("prices", store, "1.0.0", preview=True)
                self.preview(error="prices root is not a directory")
                with self.assertRaisesRegex(ValueError, "prices root is not a directory"):
                    self.install()
                self.assertEqual(self.state(), before)
                messages = []
                self.assertEqual(lock_command(self.app, check=True, out=messages.append), 2)
                self.assertEqual(len(messages), 1, messages)

    def test_https_is_cache_only_even_when_updating(self):
        self.preview(REMOTE, error="offline")
        self.snapshot.assert_not_called()
        self.install(REMOTE)
        self.snapshot.reset_mock()
        result = self.preview(REMOTE)
        self.assertEqual((result["status"], result["cache"]), ("current", "reuse"))
        self.preview(REMOTE, NEXT, update=True, error="offline")
        self.cached.write_bytes(b"drift")
        self.preview(REMOTE, error="cache differs")
        self.snapshot.assert_not_called()

    def test_bad_revision_and_failed_snapshot_are_non_mutating(self):
        self.preview(rev="HEAD", error="full 40-hex")
        self.snapshot.assert_not_called()
        self.snapshot.side_effect = ValueError("unavailable commit")
        self.preview(error="unavailable commit")
        self.assertFalse(self.snapshot.call_args.args[-1].exists())

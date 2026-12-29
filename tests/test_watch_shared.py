"""Synchronous install failures must leave the last shared build usable."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.shared.resource_profile import PROFILE_ARTIFACT
from crank_lang.tooling.check_watch import stamp
from crank_lang.tooling.watch_shared import install


@unittest.skipUnless(sys.platform == "linux", "Linux shared watch")
class SharedInstallTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name) / "out"
        self.output.mkdir()
        staging = Path(directory.name) / "staging"
        staging.mkdir()
        self.staged = [staging / name for name in ("build.json", "module.so", "module.h", "new.c")]
        for path in self.staged: path.write_text("new")
        self.previous = {}
        for name in ("module.hpp", "module_ctypes.py", "module.so", "module.h", "build.json", PROFILE_ARTIFACT):
            path = self.output / name
            path.write_text("old")
            self.previous[path] = stamp(path)
        (self.output / "module.hpp").write_text("edited")
        (self.output / "unrelated").write_text("other")

    def snapshot(self):
        return {p.name: (p.stat().st_ino, p.read_bytes()) for p in self.output.iterdir()}

    def test_receipt_failure_restores_image_headers_and_retired_sidecars(self):
        before = self.snapshot()
        self.staged[0].unlink()
        with self.assertRaises(FileNotFoundError):
            install(self.staged, self.output, self.previous)
        self.assertEqual(self.snapshot(), before)
        for path in self.staged: path.write_text("new")
        self.assertEqual(install(self.staged, self.output, self.previous),
                         [self.output / path.name for path in self.staged])
        self.assertEqual({name: value for name, (_, value) in self.snapshot().items()},
                         {"module.hpp": b"edited", "unrelated": b"other", "module.h": b"new",
                          "module.so": b"new", "build.json": b"new", "new.c": b"new"})

    def test_untracked_files_survive_but_obsolete_facts_do_not(self):
        install(self.staged[1:], self.output, {})
        for name in ("build.json", PROFILE_ARTIFACT):
            self.assertFalse((self.output / name).exists())
        self.assertEqual((self.output / "module_ctypes.py").read_text(), "old")

    def test_symlink_replacement_rolls_back_without_modifying_its_target(self):
        header = self.output / "module.h"
        header.unlink()
        header.symlink_to("unrelated")
        self.staged[0].unlink()
        with self.assertRaises(FileNotFoundError):
            install(self.staged, self.output, self.previous)
        self.assertEqual(os.readlink(header), "unrelated")
        self.assertEqual(header.read_text(), "other")

    def test_backup_failure_preserves_every_output(self):
        before = self.snapshot()
        with mock.patch("os.link", side_effect=OSError("no hard links")):
            with self.assertRaisesRegex(OSError, "no hard links"):
                install(self.staged, self.output, self.previous)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(all(path.exists() for path in self.staged))

    def test_invalid_destination_fails_before_publication(self):
        (self.output / "new.c").mkdir()
        with self.assertRaisesRegex(ValueError, "non-file"):
            install(self.staged, self.output, self.previous)
        self.assertEqual((self.output / "module.so").read_text(), "old")
        self.assertTrue(all(path.exists() for path in self.staged))

    def test_restore_failure_preserves_backup_and_restores_remaining_files(self):
        replace = os.replace

        def fail_restore(source, target):
            if source.parent.parent == self.output and target.name == "module.so":
                raise OSError("no space")
            return replace(source, target)

        self.staged[0].unlink()
        with mock.patch("os.replace", side_effect=fail_restore):
            with self.assertRaisesRegex(ValueError, "Could not restore module.so"):
                install(self.staged, self.output, self.previous)
        recovery, = self.output.glob(".watch-rollback-*")
        self.assertEqual((recovery / "module.so").read_text(), "old")
        self.assertEqual((self.output / "module.h").read_text(), "old")
        self.assertEqual((self.output / "module_ctypes.py").read_text(), "old")
        self.assertFalse((self.output / "new.c").exists())

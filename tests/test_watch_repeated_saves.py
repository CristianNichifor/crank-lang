"""Settling repeated atomic saves of the same edit, without running a compiler."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.tooling import build_watch, check_watch


class RepeatedWatchSaves(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.path = self.root / "app.crk"
        self.enterContext(mock.patch.object(build_watch, "_compiler", return_value=None))

    def replace(self, data):
        staged = self.root / "staged"
        staged.write_bytes(data)
        staged.replace(self.path)
        self.revision += 1

    def settle(self, kind, edits, *, any_save=False):
        # Distinguish saves even on a filesystem with coarse timestamps.
        self.revision = 0
        self.replace(b"before")
        saves = iter(edits)
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            data = next(saves, None)
            if data is not None: self.replace(data)

        watch = kind(None, None, sleep=pause)
        stamp = check_watch.stamp
        with mock.patch.object(check_watch, "stamp", lambda path: (*stamp(path)[:-1], self.revision)):
            with watch.files: watch.files.note(self.path)
            watch.files.any_save = any_save
            self.replace(b"edited")
            self.assertEqual(watch.settle(), {str(self.path)})
        return pauses

    def test_atomically_resaving_the_same_edit_does_not_restart_the_timer(self):
        for kind in (check_watch.Watch, build_watch.Rounds):
            with self.subTest(kind=kind):
                pauses = self.settle(kind, [b"edited"] * 8)
                self.assertEqual(pauses, [check_watch.SETTLE])

    def test_same_size_edits_still_restart_the_timer(self):
        pauses = self.settle(build_watch.Rounds, [b"latest", b"newest", b"newest"])
        self.assertEqual(pauses, [check_watch.SETTLE] * 3)

    def test_any_save_and_empty_file_keep_the_full_quiet_period(self):
        pauses = self.settle(build_watch.Rounds, [b"edited"] * 2, any_save=True)
        self.assertEqual(pauses, [check_watch.SETTLE] * 3)
        pauses = self.settle(check_watch.Watch, [b"", b""])
        self.assertEqual(pauses, [check_watch.SETTLE] * (2 + check_watch.GONE))

    def test_an_atomic_save_can_reuse_the_original_stamp_during_settling(self):
        watch = check_watch.Watch(None, None, sleep=lambda _: None)
        self.path.write_bytes(b"before")
        with watch.files: watch.files.note(self.path)
        original = watch.files.held[str(self.path)][0]
        self.path.write_bytes(b"edited")
        different = (*original[:-1], original[-1] + 1)
        with mock.patch.object(check_watch, "stamp", side_effect=[different, original, original]):
            self.assertEqual(watch.settle(), {str(self.path)})

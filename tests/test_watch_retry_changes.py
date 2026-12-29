"""Changes that land while an interrupted watch attempt is settling."""
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest import mock

from crank_lang.frontend.target_files import asked, select_file
from crank_lang.tooling import build_watch, check_watch


class RetryChanges(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.enterContext(mock.patch.object(build_watch, "_compiler", return_value=None))

    def test_collection_update_and_target_switch_share_one_report(self):
        config = self.root / "crank.toml"
        staged = self.root / "staged"
        old, new = self.root / "one", self.root / "two"
        old.mkdir()
        new.mkdir()
        initial = old / "lib.crk"
        selected = new / "lib.native.crk"
        selected.write_bytes(b"selected")
        entry = self.root / "app.crk"
        for kind in (check_watch.Watch, build_watch.Rounds):
            with self.subTest(kind=kind):
                config.write_text('[collections]\nlib = "one"\n')
                staged.write_text('[collections]\nlib = "two"\n')
                initial.write_bytes(b"old")
                attempts, reports = [], []

                def attempt(_):
                    asked(entry)
                    asked(config)
                    folder = self.root / tomllib.loads(config.read_text())["collections"]["lib"]
                    attempts.append(select_file(folder / "lib.crk", "native"))
                    if len(attempts) == 1: staged.replace(config)
                    return 0, "", ""

                def settle(_):
                    initial.unlink(missing_ok=True)

                watch = kind(attempt, lambda *args: reports.append(args), sleep=settle)
                watch.round(2, {str(entry)})
                self.assertEqual(attempts, [initial, selected])
                self.assertEqual(len(reports), 1)
                self.assertEqual(reports[0][1], sorted(map(str, (entry, config, initial))))
                self.assertNotIn(str(initial), watch.files.held)
                self.assertIn(str(selected), watch.files.held)
                initial.write_bytes(b"obsolete")
                self.assertFalse(watch.files.changed())

    def test_target_created_while_settling_is_reported_with_the_plain_file_removal(self):
        plain = self.root / "lib.crk"
        native = self.root / "lib.native.crk"
        plain.write_bytes(b"old")
        attempts, reports = [], []

        def attempt(_):
            attempts.append(select_file(plain, "native"))
            if len(attempts) == 1: plain.unlink()
            return 0, "", ""

        def settle(_):
            if not native.exists(): native.write_bytes(b"new")

        watch = build_watch.Rounds(attempt, lambda *args: reports.append(args), sleep=settle, incremental=True)
        watch.round(2, set())
        self.assertEqual(attempts, [plain, native])
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0][1], sorted(map(str, (plain, native))))

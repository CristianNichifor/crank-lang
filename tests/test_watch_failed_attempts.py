"""Retry stale diagnostics without invoking a compiler or linker."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.frontend.target_files import asked
from crank_lang.tooling import build_watch, check_watch


class FailedWatchAttempts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name).resolve() / "module.crk"
        self.source.write_bytes(b"broken")
        self.enterContext(mock.patch.object(build_watch, "_compiler", return_value=None))
        self.enterContext(mock.patch.object(check_watch, "stamp", return_value=check_watch.stamp(self.source)))

    def test_equal_stamp_repair_during_a_failure_discards_the_stale_message(self):
        for kind, options in ((check_watch.Watch, {}), (build_watch.Rounds, {}),
                              (build_watch.Rounds, {"incremental": True})):
            with self.subTest(kind=kind, options=options):
                self.source.write_bytes(b"broken")
                reads, answers = [], []

                def attempt(_):
                    asked(self.source)
                    reads.append(self.source.read_bytes())
                    if reads[-1] == b"broken":
                        # Ordinary checking or linking after an incremental fallback.
                        self.source.write_bytes(b"edited")
                        return 1, "", "stale diagnostic"
                    return 0, "ok", ""

                watch = kind(attempt, lambda *args: answers.append(args), sleep=lambda _: None, **options)
                watch.round(2, set())
                self.assertEqual(reads, [b"broken", b"edited"])
                self.assertEqual(answers, [(2, [str(self.source)], 1, 0, "ok", "")])

    def test_failure_after_an_identical_save_is_reported_once(self):
        def attempt(_):
            asked(self.source)
            self.source.write_bytes(b"broken")
            return 1, "", "link failed"

        build = mock.Mock(side_effect=attempt)
        publish = mock.Mock()
        watch = build_watch.Rounds(build, publish, sleep=lambda _: None)
        watch.round(1, set())
        build.assert_called_once_with(watch)
        publish.assert_called_once_with(1, [], 1, 1, "", "link failed")

"""Filesystem work and freshness boundaries of native watch, without a compiler."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.tooling import build_watch, check_watch


class WatchRoundIOTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.files = [self.root / f"{n}.crk" for n in range(4)]
        for path in self.files: path.write_bytes(b"before")
        compiler = mock.patch.object(build_watch, "_compiler", return_value=None)
        self.driver = compiler.start()
        self.addCleanup(compiler.stop)

    def start(self, watch, paths):
        with watch.files:
            for path in paths: watch.files.note(path)

    def wait(self, watch):
        ticks = iter(range(check_watch.GONE + 5))
        watch.closed = lambda: next(ticks, None) is None
        return watch.wait()

    def test_one_stamp_per_file_both_before_install_and_after_build(self):
        for incremental, foreign in ((False, False), (True, False), (False, True)):
            with self.subTest(incremental=incremental, foreign=foreign):
                watch = build_watch.Rounds(None, None, incremental=incremental)
                watch.used_incremental, watch.foreign_inputs = incremental, foreign
                self.start(watch, self.files)
                with (mock.patch.object(check_watch, "stamp", wraps=check_watch.stamp) as stamp,
                      mock.patch.object(check_watch, "content", wraps=check_watch.content) as contents):
                    watch.install([], self.root)
                    self.assertFalse(watch.changed_during_round())
                expected = list(map(str, self.files)) * 2
                self.assertEqual([call.args[0] for call in stamp.call_args_list], expected)
                self.assertEqual([call.args[0] for call in contents.call_args_list], expected if incremental or foreign else [])

    def test_changed_stamp_invalidates_even_when_bytes_have_reverted(self):
        watch = build_watch.Rounds(None, None)
        first = self.files[0]
        self.start(watch, self.files)
        seen = check_watch.stamp(first)
        changed = (*seen[:-1], seen[-1] + 1)
        stamp = check_watch.stamp
        with mock.patch.object(check_watch, "stamp", lambda path: changed if Path(path) == first else stamp(path)):
            with self.assertRaisesRegex(ValueError, "file changed"):
                watch.install([], self.root)
        self.assertEqual(set(watch.changed_during_round()), {str(first)})
        self.start(watch, self.files)
        self.assertFalse(watch.changed_during_round())

    def test_native_validation_matches_two_pass_reference_on_mixed_inputs(self):
        missing = self.root / "missing"
        watch = build_watch.Rounds(None, None, incremental=True)
        reference = check_watch.Watch(None, None)
        paths = [*self.files, missing, self.root]
        for observer in (watch, reference): self.start(observer, paths)
        self.files[0].write_bytes(b"after!")
        self.files[1].unlink()
        self.files[2].unlink()
        self.files[2].mkdir()
        missing.write_bytes(b"new")
        (self.root / "Crank.toml").write_text("")
        watch.used_incremental = True
        expected = reference.changed_during_round(read=True)
        self.assertEqual(watch.changed_during_round(), expected)
        self.assertEqual(watch.files.held, reference.files.held)
        self.assertEqual(watch.files.changed(), reference.files.changed())

    def test_one_settle_interval_and_only_two_probes_on_a_stable_edit(self):
        pauses = []
        watch = build_watch.Rounds(None, None, sleep=pauses.append)
        self.start(watch, self.files)
        self.driver.reset_mock()
        self.files[0].write_bytes(b"changed")
        with mock.patch.object(check_watch, "stamp", wraps=check_watch.stamp) as stamp:
            self.assertEqual(self.wait(watch), {str(self.files[0])})
        self.assertEqual(pauses, [check_watch.POLL, check_watch.SETTLE])
        self.assertEqual(stamp.call_count, len(self.files) * 2)
        self.assertEqual(self.driver.call_count, 2)

    def test_full_sweep_rechecks_an_equal_stamp_and_sees_a_second_edit(self):
        pauses = []
        first, second = self.files[:2]

        def pause(seconds):
            pauses.append(seconds)
            if pauses == [check_watch.POLL, check_watch.SETTLE]: second.write_bytes(b"second")
            if len(pauses) > 3: self.fail("settling did not finish")

        watch = build_watch.Rounds(None, None, sleep=pause)
        self.start(watch, self.files)
        first.write_bytes(b"first!")
        with (mock.patch.object(check_watch, "SWEEP", 1),
              mock.patch.object(check_watch, "stamp", lambda path: watch.files.held[str(path)][0]),
              mock.patch.object(check_watch, "content", wraps=check_watch.content) as contents):
            self.assertEqual(self.wait(watch), {str(first), str(second)})
        self.assertEqual(pauses, [check_watch.POLL, check_watch.SETTLE, check_watch.SETTLE])
        self.assertEqual(contents.call_count, 3 * len(self.files))

    def test_directory_poll_promotes_to_two_full_observations(self):
        watch = build_watch.Rounds(None, None, sleep=lambda _: None)
        first = self.files[0]
        self.start(watch, [self.root, first])
        first.write_bytes(b"second")
        (self.root / "Crank.toml").write_bytes(b"")
        old, _ = watch.files.held[str(self.root)]
        directory = (*old[:-1], old[-1] + 1)
        with (mock.patch.object(check_watch, "stamp", lambda path: directory if path == str(self.root) else watch.files.held[path][0]),
              mock.patch.object(check_watch, "content", wraps=check_watch.content) as contents):
            self.assertEqual(self.wait(watch), {str(self.root), str(first)})
        self.assertEqual(contents.call_count, 5)

    def test_disappearance_keeps_the_long_settle_period(self):
        pauses = []
        watch = build_watch.Rounds(None, None, sleep=pauses.append)
        path = self.files[0]
        self.start(watch, [path])
        path.unlink()
        self.assertEqual(self.wait(watch), {str(path)})
        self.assertEqual(pauses, [check_watch.POLL, *([check_watch.SETTLE] * check_watch.GONE)])

    def test_rejected_install_retries_even_if_a_missing_input_disappears_again(self):
        missing = self.root / "candidate.crk"
        attempts, answers = [], []

        def build(watch):
            attempts.append(True)
            watch.files.note(missing)
            if len(attempts) == 1: missing.write_bytes(b"briefly present")
            try:
                watch.install([], self.root)
            except ValueError as error:
                missing.unlink()
                return 1, "", str(error)
            return 0, "", ""

        watch = build_watch.Rounds(build, lambda *answer: answers.append(answer), sleep=lambda _: None, incremental=True)
        watch.round(2, set())
        self.assertEqual(len(attempts), 2)
        self.assertEqual(answers, [(2, [str(missing)], 1, 0, "", "")])
        self.assertFalse(watch.changed_during_round())

    def test_restoring_the_driver_after_rejection_keeps_the_retry_and_new_edits(self):
        path = self.files[0]
        watch = build_watch.Rounds(None, None)
        with watch.files:
            watch.files.note(path)
            self.driver.return_value = ("compiler", "compiler", check_watch.stamp(path))
            with self.assertRaisesRegex(ValueError, "file changed"):
                watch.install([], self.root)
            self.driver.return_value = None
            path.write_bytes(b"later")
        self.assertEqual(set(watch.changed_during_round()), {"compiler", str(path)})
        self.start(watch, [path])
        self.assertFalse(watch.changed_during_round())

    def test_closed_output_stops_settling_before_probing_the_missing_file_again(self):
        pauses = []
        path = self.files[0]
        watch = build_watch.Rounds(None, None, sleep=pauses.append, closed=lambda: check_watch.SETTLE in pauses)
        self.start(watch, [path])
        path.unlink()
        with mock.patch.object(check_watch, "stamp", wraps=check_watch.stamp) as stamp:
            with self.assertRaises(check_watch.Closed): watch.wait()
        self.assertEqual(pauses, [check_watch.POLL, check_watch.SETTLE])
        self.assertEqual(stamp.call_count, 1)

    def test_closed_output_during_a_build_cancels_the_retry(self):
        path = self.files[0]
        finished = False

        def build(watch):
            nonlocal finished
            watch.files.note(path)
            path.write_bytes(b"edited")
            finished = True
            return 1, "", "changed during build"

        check, publish, pause = mock.Mock(side_effect=build), mock.Mock(), mock.Mock()
        watch = build_watch.Rounds(check, publish, sleep=pause, closed=lambda: finished)
        with self.assertRaises(check_watch.Closed): watch.round(1, set())
        check.assert_called_once_with(watch)
        publish.assert_not_called()
        pause.assert_not_called()

    def test_closed_output_after_settling_prevents_another_build(self):
        check = mock.Mock(return_value=(0, "", ""))
        watch = build_watch.Rounds(check, mock.Mock(), closed=lambda: True)
        with self.assertRaises(check_watch.Closed): watch.round(2, {str(self.files[0])})
        check.assert_not_called()

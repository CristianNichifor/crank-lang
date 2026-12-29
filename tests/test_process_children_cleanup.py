"""Inject host failures at the boundaries of process.Children ownership."""
import unittest
from unittest.mock import Mock, call, patch

from crank_lang.interpreter import os_children as children


class ChildCleanupTests(unittest.TestCase):
    def test_pipe_setup_failure_stops_and_reaps_the_unpublished_child(self):
        for fail_at in (0, 1):
            running = children.Children()
            files = [Mock(), Mock()]
            slot = bytearray(children.SLOT)
            with (self.subTest(fail_at=fail_at), patch.object(children, '_WINDOWS', False),
                  patch.object(children, 'sys', Mock(platform='linux')),
                  patch.object(children.tempfile, 'TemporaryFile', side_effect=files),
                  patch.object(children.subprocess, 'Popen') as launch,
                  patch.object(children.os, 'set_blocking', side_effect=[None] * fail_at + [OSError()])):
                self.assertEqual(running.start(b'worker\0', slot), children.FAILED)
                process = launch.return_value
                process.kill.assert_called_once_with()
                process.wait.assert_called_once_with()
                for stream in [*files, process.stdout, process.stderr]:
                    stream.close.assert_called_once_with()
                self.assertEqual((running.running, running.started, any(slot)), ({}, 0, False))

    def test_capture_permission_failure_is_distinct_from_launch_refusal(self):
        first = Mock()
        with (patch.object(children, '_WINDOWS', False),
              patch.object(children.tempfile, 'TemporaryFile', side_effect=[first, PermissionError()]),
              patch.object(children.subprocess, 'Popen') as launch):
            self.assertEqual(children.Children().start(b'worker\0', bytearray(children.SLOT)), children.FAILED)
            first.close.assert_called_once_with()
            launch.assert_not_called()
        with (patch.object(children, '_WINDOWS', False),
              patch.object(children.tempfile, 'TemporaryFile', side_effect=[Mock(), Mock()]),
              patch.object(children.subprocess, 'Popen', side_effect=PermissionError())):
            self.assertEqual(children.Children().start(b'worker\0', bytearray(children.SLOT)), children.PERMISSION_DENIED)

    def test_windows_descriptor_setup_failure_releases_every_duplicate(self):
        for last in (OSError(), 9):
            with self.subTest(last=last), patch.object(children, 'os') as host:
                host.name = 'nt'
                host.dup.side_effect = [0, 2, last]
                host.set_inheritable.side_effect = OSError()
                with self.assertRaises(OSError):
                    children._above(7)
                expected = [call(0), call(2)]
                if last == 9: expected.append(call(9))
                self.assertCountEqual(host.close.call_args_list, expected)

    def test_failed_close_drops_both_copies_and_retires_only_the_finished_child(self):
        running = children.Children()
        captures = [Mock(), Mock()]
        captures[0].close.side_effect = OSError()
        sibling = Mock()
        with (patch.object(children, '_WINDOWS', False),
              patch.object(children.tempfile, 'TemporaryFile', side_effect=captures),
              patch.object(children.subprocess, 'Popen') as launch,
              patch.object(children, '_above', side_effect=[10, 11]),
              patch.object(children.os, 'close') as close):
            launch.return_value.returncode = 0
            launch.return_value.poll.return_value = 0
            slot = bytearray(children.SLOT)
            slot[64:] = bytes([255]) * 8
            self.assertEqual(running.start(b'worker\0', slot), 0)
            running.running[2] = sibling
            slots = slot + bytearray([2]) + bytearray(children.SLOT - 1)
            self.assertEqual(running.wait_any(slots), 0)
            self.assertEqual(running.running, {2: sibling})
            self.assertEqual(slots[:8], b'\xff' * 8)
            self.assertEqual(slots[40:44], b'\xff' * 4)
            self.assertCountEqual(close.call_args_list, [call(10), call(11)])
            captures[1].close.assert_called_once_with()
            sibling.ask.assert_not_called()

    def test_owner_reaps_every_child_despite_a_failed_capture_close(self):
        running = children.Children()
        captures = [Mock() for _ in range(4)]
        captures[0].close.side_effect = OSError()
        processes = [Mock(), Mock()]
        with (patch.object(children, '_WINDOWS', False),
              patch.object(children.tempfile, 'TemporaryFile', side_effect=captures),
              patch.object(children.subprocess, 'Popen', side_effect=processes)):
            slots = bytearray()
            for _ in processes:
                slot = bytearray(children.SLOT)
                slot[64:] = bytes([255]) * 8
                self.assertEqual(running.start(b'worker\0', slot), 0)
                slots.extend(slot)
            self.assertEqual(running.stop(slots), 0)
            self.assertFalse(running.running)
            for process in processes:
                process.kill.assert_called_once_with()
                process.wait.assert_called_once_with()
            for capture in captures:
                capture.close.assert_called_once_with()

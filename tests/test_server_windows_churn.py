"""Offline checks for the manual Winsock echo trial."""
import json
import socket
import unittest
from unittest.mock import MagicMock, Mock, patch

from tools.bench import server_windows_churn as churn


def client():
    peer = MagicMock()
    peer.__enter__.return_value = peer
    pending = bytearray()
    peer.sendall.side_effect = pending.extend

    def recv(size):
        # Even a tiny payload may take more than one read.
        end = min(3, size)
        result = bytes(pending[:end])
        del pending[:end]
        return result

    peer.recv.side_effect = recv
    return peer


class WindowsChurn(unittest.TestCase):
    def setUp(self):
        self.replace(churn, "print", Mock())
        self.child = MagicMock(_crank_server_event=123)
        self.child.poll.return_value = None
        self.report = {"windows": [], "passed": False}
        self.clients = [client() for _ in range(4)]
        self.replace(churn, "SLOTS", 2)
        self.replace(churn, "WINDOWS", 2)
        self.connect = self.replace(churn.socket, "create_connection", Mock(side_effect=self.clients))
        self.ended = self.replace(churn._listen, "ended", Mock(side_effect=self.stop))
        self.close = self.replace(churn._listen, "close_server_event", Mock())
        self.memory = self.replace(churn, "memory", Mock(side_effect=[
            {"working_set_bytes": 4, "peak_working_set_bytes": n} for n in range(5, 9)]))

    def replace(self, owner, name, value):
        change = patch.object(owner, name, value, create=name == "print")
        self.addCleanup(change.stop)
        return change.start()

    def stop(self, child, timeout):
        self.assertEqual((child, timeout), (self.child, churn.TIMEOUT))
        child.poll.return_value = 0
        return 0

    def test_partial_reads_full_windows_and_clean_shutdown(self):
        churn.exercise(self.child, 1234, self.report)
        self.assertTrue(self.report["passed"])
        self.assertEqual(self.report["connections"], 4)
        self.assertEqual(self.report["replies"], 8)
        self.assertEqual(self.report["reused_slots"], 2)
        self.assertEqual(self.report["peak_working_set_bytes"], 8)
        self.assertEqual(self.report["windows"][1]["full"]["peak_working_set_bytes"], 7)
        self.assertEqual(self.report["exit_code"], 0)
        self.child.kill.assert_not_called()
        self.ended.assert_called_once()
        self.close.assert_called_once_with(self.child)
        for i, peer in enumerate(self.clients):
            peer.shutdown.assert_called_once_with(socket.SHUT_WR)
            peer.__exit__.assert_called_once()
            self.assertEqual(peer.sendall.call_args.args[0], f"{1 + i // 2:02}/{i % 2:03}/again".encode())

    def test_wrong_generation_and_missing_reply_fail_and_release(self):
        self.clients[2].recv.side_effect = [b"01/000/first"]
        with self.assertRaisesRegex(RuntimeError, "expected"):
            churn.exercise(self.child, 1234, self.report)
        self.assertFalse(self.report["passed"])
        self.assertEqual(len(self.report["windows"]), 1)
        self.child.kill.assert_called_once()
        self.child.wait.assert_called_once()
        self.close.assert_called_once_with(self.child)
        with self.assertRaisesRegex(RuntimeError, "expected"):
            churn.echo(Mock(recv=Mock(return_value=b"")), b"first")

    def test_extra_bytes_are_not_eof(self):
        self.clients[0].recv.side_effect = [b"01/000/first", b"01/000/again", b"x"]
        with self.assertRaisesRegex(RuntimeError, "unexpected data"):
            churn.exercise(self.child, 1234, self.report)
        self.assertFalse(self.report["passed"])
        self.ended.assert_not_called()

    def test_missing_event_must_not_terminate_as_success(self):
        self.child._crank_server_event = None
        with self.assertRaisesRegex(RuntimeError, "stop event"):
            churn.exercise(self.child, 1234, self.report)
        self.ended.assert_not_called()
        self.assertFalse(self.report["passed"])

    def test_failed_shutdown_is_not_a_pass(self):
        self.ended.side_effect = None
        self.ended.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "shutdown"):
            churn.exercise(self.child, 1234, self.report)
        self.assertFalse(self.report["passed"])
        self.close.assert_called_once_with(self.child)

    def test_nearest_rank_in_microseconds(self):
        self.assertEqual(churn.latency([i * 1000 for i in range(100, 0, -1)]),
                         {"p50": 50, "p95": 95, "p99": 99, "p100": 100})

    def test_launch_grant_and_partial_report(self):
        listener = MagicMock()
        listener.__enter__.return_value = listener
        listener.getsockname.return_value = ("127.0.0.1", 1234)
        listener.fileno.return_value = 19
        self.replace(churn.sys, "platform", "win32")
        self.replace(churn.platform, "platform", Mock(return_value="Windows"))
        self.replace(churn._listen, "bound_listener", Mock(return_value=listener))
        self.replace(churn._listen, "lowered", Mock(return_value=(None, None)))
        self.replace(churn._listen, "built", Mock(return_value="echo.exe"))
        start = self.replace(churn._listen, "start", Mock(return_value=self.child))
        self.clients[2].recv.side_effect = TimeoutError
        output = Mock()
        with self.assertRaises(TimeoutError):
            churn.run(output)
        self.assertEqual(start.call_args.args[4:], ("2,19,2,2,1234,127.0.0.1,127.0.0.1/32",
                                                   churn._listen.SERVER_VARIABLE))
        partial = json.loads(output.write_text.call_args.args[0])
        self.assertFalse(partial["passed"])
        self.assertEqual(len(partial["windows"]), 1)

    def test_manual_windows_only(self):
        workflow = (churn.ROOT / ".github/workflows/server-windows-churn.yml").read_text(encoding="utf-8")
        self.assertEqual(workflow.split("\non:\n")[1].split("permissions:")[0].strip(), "workflow_dispatch:")
        self.assertIn("runs-on: windows-latest", workflow)
        self.assertIn("python -m tools.bench.server_windows_churn --output windows-churn.json", workflow)
        with patch.object(churn.sys, "platform", "linux"), self.assertRaisesRegex(RuntimeError, "native Windows"):
            churn.run(None)
        self.connect.assert_not_called()

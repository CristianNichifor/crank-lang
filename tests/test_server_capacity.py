"""Capacity driver contracts without a compiler, sockets or host limit changes."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from tools.bench import server_capacity as capacity


class CapacityReports(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name) / "capacity.json"
        self.host = {"sha": "a" * 40, "os": "Linux"}
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.dict(os.environ, GITHUB_ACTIONS="true"))
        self.enterContext(patch.object(capacity, "host_info", return_value=self.host))
        self.build = self.enterContext(patch.object(capacity, "build", return_value=nullcontext()))
        self.stage = self.enterContext(patch.object(capacity, "run_stage"))

    def invoke(self, *args):
        return capacity.main(["--output", str(self.output), *args])

    def report(self):
        return json.loads(self.output.read_text(encoding="utf-8"))

    def test_defaults_keep_each_successful_size_separate(self):
        self.stage.side_effect = lambda size: {"size": size, "status": "passed", "occupied": size}
        self.assertEqual(self.invoke(), 0)
        data = self.report()
        self.assertEqual(data["host"], self.host)
        self.assertEqual(data["status"], "passed")
        self.assertEqual(self.stage.call_args_list, [call(1000), call(5000), call(10000)])
        self.assertEqual([stage["occupied"] for stage in data["stages"]], [1000, 5000, 10000])

    def test_host_ceiling_cannot_qualify_the_larger_size(self):
        self.stage.side_effect = [
            {"size": 5000, "status": "passed", "occupied": 5000},
            {"size": 10000, "status": "unavailable", "reason": "hard limit"},
        ]
        self.assertEqual(self.invoke("--sizes", "5000", "10000"), 0)
        data = self.report()
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["stages"][0]["occupied"], 5000)
        self.assertEqual(data["stages"][1]["reason"], "hard limit")

    def test_failed_stage_preserves_completed_work_and_stops(self):
        self.stage.side_effect = [
            {"size": 1000, "status": "passed", "occupied": 1000},
            {"size": 5000, "status": "failed", "reason": "missing reply"},
        ]
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.stage.call_args_list, [call(1000), call(5000)])
        data = self.report()
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["stages"][0]["occupied"], 1000)
        self.assertEqual(data["stages"][1]["reason"], "missing reply")

    def test_report_survives_an_interrupted_stage(self):
        self.stage.side_effect = [{"size": 1000, "status": "passed"}, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.invoke()
        data = self.report()
        self.assertEqual(data["status"], "running")
        self.assertEqual(data["stages"], [{"size": 1000, "status": "passed"}])
        self.assertEqual(data["sizes"], [1000, 5000, 10000])

    def test_local_run_refused_before_building(self):
        with patch.dict(os.environ, GITHUB_ACTIONS="false"), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exit:
            self.invoke()
        self.assertEqual(exit.exception.code, 2)
        self.build.assert_not_called()
        self.stage.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_invalid_sizes_fail_before_building(self):
        for sizes in (("2",), ("10001",), ("1000", "1000"), ("5000", "1000")):
            with self.subTest(sizes=sizes), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exit:
                self.invoke("--sizes", *sizes)
            self.assertEqual(exit.exception.code, 2)
        self.build.assert_not_called()
        self.stage.assert_not_called()


class CapacityPreflight(unittest.TestCase):
    def setUp(self):
        self.limits = Mock(RLIMIT_NOFILE=7, RLIM_INFINITY=-1)
        self.enterContext(patch.dict(sys.modules, resource=self.limits))
        self.enterContext(patch.object(capacity, "timeout", return_value=nullcontext()))
        self.exercise = self.enterContext(patch.object(capacity, "exercise"))

    def test_raise_before_exercise_and_restore_after_failure(self):
        self.limits.getrlimit.side_effect = [(64, 4096), (1200, 4096)]

        def fail(size, stage):
            self.limits.setrlimit.assert_called_once_with(7, (1200, 4096))
            stage["occupied"] = size
            raise TimeoutError("drain timeout")

        self.exercise.side_effect = fail
        result = capacity.run_stage(1000)
        self.assertEqual(result["status"], "failed")
        self.assertIn("drain timeout", result["reason"])
        self.assertEqual(result["occupied"], 1000)
        self.assertEqual(result["effective_soft"], 1200)
        self.assertEqual(self.limits.setrlimit.call_args_list, [call(7, (1200, 4096)), call(7, (64, 4096))])

    def test_insufficient_hard_limit_prevents_load(self):
        self.limits.getrlimit.return_value = (256, 10199)
        result = capacity.run_stage(10000)
        self.assertEqual(result["status"], "unavailable")
        self.assertTrue(result["reason"])
        self.limits.setrlimit.assert_not_called()
        self.exercise.assert_not_called()

    def test_raise_refused_with_unlimited_hard_limit_prevents_load(self):
        self.limits.getrlimit.return_value = (256, -1)
        self.limits.setrlimit.side_effect = ValueError("system ceiling")
        result = capacity.run_stage(5000)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("system ceiling", result["reason"])
        self.exercise.assert_not_called()

    def test_existing_limit_keeps_its_value_and_records_metrics(self):
        self.limits.getrlimit.return_value = (5200, -1)
        metrics = {"occupied": 5000, "idle_cpu_ms": 0.1, "peak_rss_bytes": 2048,
                   "fairness_turns": 83, "stop_ms": 9.5, "replaced": 50}
        self.exercise.side_effect = lambda size, stage: stage.update(metrics)
        result = capacity.run_stage(5000)
        self.assertEqual(result["status"], "passed")
        self.assertEqual({key: result[key] for key in metrics}, metrics)
        self.limits.setrlimit.assert_not_called()


class CapacityPeers(unittest.TestCase):
    def test_client_exhaustion_and_refused_connections_are_distinct(self):
        with patch.object(capacity.socket, "create_connection") as connect:
            connect.side_effect = OSError(errno.EMFILE, "no descriptors")
            with self.assertRaises(capacity.Unavailable):
                capacity.client(1234)
            connect.side_effect = ConnectionRefusedError(errno.ECONNREFUSED, "refused")
            with self.assertRaises(ConnectionRefusedError):
                capacity.client(1234)

    def test_pending_reply_requires_every_byte_and_terminator(self):
        peer = Mock()
        peer.recv.side_effect = [b"bb", b"b", b"\n"]
        capacity.drain_reply(peer, 3)
        for blocks in ([b"bb", b""], [b"bbx", b"\n"], [b"bbb", b""]):
            with self.subTest(blocks=blocks), self.assertRaises(AssertionError):
                peer.recv.side_effect = blocks
                capacity.drain_reply(peer, 3)

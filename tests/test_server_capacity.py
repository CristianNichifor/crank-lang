"""Mocked capacity contracts and a Darwin-only Actions descriptor probe."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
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
        self.stage.side_effect = lambda size, counter: {"size": size, "status": "passed", "occupied": size}
        self.assertEqual(self.invoke(), 0)
        data = self.report()
        self.assertEqual(data["host"], self.host)
        self.assertEqual(data["status"], "passed")
        self.assertEqual(self.stage.call_args_list, [call(1000, None), call(5000, None), call(10000, None)])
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
        self.assertEqual(self.stage.call_args_list, [call(1000, None), call(5000, None)])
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

        def fail(size, stage, counter):
            self.limits.setrlimit.assert_called_once_with(7, (1200, 4096))
            stage["occupied"] = size
            raise TimeoutError("drain timeout")

        self.exercise.side_effect = fail
        result = capacity.run_stage(1000, Mock())
        self.assertEqual(result["status"], "failed")
        self.assertIn("drain timeout", result["reason"])
        self.assertEqual(result["occupied"], 1000)
        self.assertEqual(result["effective_soft"], 1200)
        self.assertEqual(self.limits.setrlimit.call_args_list, [call(7, (1200, 4096)), call(7, (64, 4096))])

    def test_insufficient_hard_limit_prevents_load(self):
        self.limits.getrlimit.return_value = (256, 10199)
        result = capacity.run_stage(10000, Mock())
        self.assertEqual(result["status"], "unavailable")
        self.assertTrue(result["reason"])
        self.limits.setrlimit.assert_not_called()
        self.exercise.assert_not_called()

    def test_raise_refused_with_unlimited_hard_limit_prevents_load(self):
        self.limits.getrlimit.return_value = (256, -1)
        self.limits.setrlimit.side_effect = ValueError("system ceiling")
        result = capacity.run_stage(5000, Mock())
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("system ceiling", result["reason"])
        self.exercise.assert_not_called()

    def test_existing_limit_keeps_its_value_and_records_metrics(self):
        self.limits.getrlimit.return_value = (5200, -1)
        metrics = {"occupied": 5000, "idle_cpu_ms": 0.1, "peak_rss_bytes": 2048,
                   "fairness_turns": 83, "stop_ms": 9.5, "replaced": 50}
        self.exercise.side_effect = lambda size, stage, counter: stage.update(metrics)
        result = capacity.run_stage(5000, Mock())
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


class CapacityChurn(unittest.TestCase):
    def setUp(self):
        self.server = Mock()
        self.server.reset.side_effect = lambda peer: peer.close()
        self.server.until.side_effect = lambda predicate: self.assertTrue(predicate(), "slots not released")
        self.original = [Mock() for _ in range(5)]
        self.new = [Mock() for _ in range(5)]
        self.peers = self.original.copy()
        self.stage = {}
        self.count = Mock()
        self.count.side_effect = [11, 9, 11, 9, 11, 10, 11]
        self.client = self.enterContext(patch.object(capacity, "client", side_effect=self.new))
        self.echo = self.enterContext(patch.object(capacity, "echo_round"))
        # Snapshot mutable peer lists before the next wave replaces their slots.
        self.probes = {}
        self.echo.side_effect = lambda peers, tag: self.probes.update({tag: peers.copy()})

    def churn(self):
        capacity.churn(self.server, Mock(), 1234, self.peers, self.stage, self.count)

    def test_rotating_waves_keep_survivors_and_verify_every_refill(self):
        self.churn()
        self.assertEqual(self.stage["replaced"], 5)
        self.assertEqual([wave["responsive"] for wave in self.stage["churn"]], [3, 3, 4])
        self.assertEqual([wave["occupied"] for wave in self.stage["churn"]], [5, 5, 5])
        self.assertEqual(list(self.probes), [f"{phase}-{i}" for i in range(1, 4)
                                             for phase in ("retained", "refilled")])
        a, b, c, d, e = self.new
        self.assertEqual(self.probes["retained-2"], [a, self.original[2], b])
        self.assertEqual(self.probes["refilled-3"], [a, c, e, b, d])
        for peer in self.original:
            peer.close.assert_called_once_with()

    def test_recovery_times_cover_reconnect_and_validated_replies_for_each_wave(self):
        ticks = [1_000_000, 2_500_000, 3_750_000, 6_000_000, 8_000_000, 9_000_000,
                 10_000_000, 10_123_456, 11_654_321]
        with patch.object(capacity.time, "monotonic_ns", side_effect=ticks):
            self.churn()
        self.assertEqual([(wave["reconnected"], wave["reconnect_ms"], wave["recovery_ms"])
                          for wave in self.stage["churn"]], [(2, 1.5, 2.75), (2, 2, 3), (1, 0.123, 1.654)])

    def test_invalid_timing_cannot_qualify_a_wave(self):
        for ticks in ([10, 9], [10, 12, 11]):
            with self.subTest(ticks=ticks), patch.object(capacity.time, "monotonic_ns", side_effect=ticks):
                self.count.side_effect = [11, 9]
                with self.assertRaisesRegex(AssertionError, "clock regressed"):
                    self.churn()
                self.assertNotIn("recovery_ms", self.stage["churn"][0])
                self.assertEqual(self.stage["replaced"], 0)

    def test_missing_reply_preserves_reconnect_time_without_claiming_recovery(self):
        self.echo.side_effect = [None, TimeoutError("no response")]
        with self.assertRaises(TimeoutError):
            self.churn()
        self.assertIn("reconnect_ms", self.stage["churn"][0])
        self.assertNotIn("recovery_ms", self.stage["churn"][0])

    def test_unreleased_slots_prevent_refill(self):
        self.count.side_effect = [11, 10]
        with self.assertRaisesRegex(AssertionError, "round 1 release: expected 9 descriptors, observed 10"):
            self.churn()
        self.client.assert_not_called()
        self.assertEqual(self.stage["churn"][0]["remaining_descriptors"], 10)

    def test_growth_despite_correct_replies_does_not_count_as_replacement(self):
        self.count.side_effect = [11, 9, 11, 9, 12]
        with self.assertRaisesRegex(AssertionError, "round 2"):
            self.churn()
        self.assertEqual(self.stage["replaced"], 2)
        self.assertIn("recovery_ms", self.stage["churn"][0])
        self.assertNotIn("recovery_ms", self.stage["churn"][1])

    def test_partial_refill_closes_original_and_replacement_clients(self):
        import tests

        self.server.served.return_value = nullcontext((Mock(), 1234))
        self.client.side_effect = [*self.original, self.new[0], capacity.Unavailable("client limit")]
        with (
            patch.object(tests, "test_server", self.server, create=True),
            patch.object(capacity, "cpu_seconds", return_value=0),
            patch.object(capacity.time, "sleep"),
            self.assertRaises(capacity.Unavailable),
        ):
            capacity.exercise(5, self.stage, self.count)
        for peer in [*self.original, self.new[0]]:
            peer.close.assert_called()
        self.assertEqual(self.stage["replaced"], 0)
        self.assertEqual(self.stage["churn"][0]["reconnected"], 1)
        self.assertNotIn("reconnect_ms", self.stage["churn"][0])
        self.assertNotIn("recovery_ms", self.stage["churn"][0])
        self.assertNotIn("occupied", self.stage["churn"][0])


class CapacityDescriptors(unittest.TestCase):
    def test_linux_uses_procfs_without_building(self):
        with patch.object(sys, "platform", "linux"), patch.object(capacity, "command") as command, \
                patch.object(os, "listdir", return_value=["0", "1", "3"]) as listing:
            self.assertEqual(capacity.descriptor_counter(Path("."))(Mock(pid=123)), 3)
        listing.assert_called_once_with("/proc/123/fd")
        command.assert_not_called()

    def test_darwin_builds_once_and_rejects_truncated_readings(self):
        import ctypes

        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(capacity, "command") as command,
            patch.object(ctypes, "CDLL") as loader,
            patch.object(ctypes, "get_errno", return_value=errno.EOVERFLOW),
        ):
            native = loader.return_value.server_fd_count
            native.side_effect = [10007, 6673, -1]
            counter = capacity.descriptor_counter(Path("."))
            child = Mock(pid=123)
            self.assertEqual(counter(child), 10007)
            self.assertEqual(counter(child), 6673)
            with self.assertRaisesRegex(OSError, "PROC_PIDLISTFDS for pid 123") as raised:
                counter(child)
            self.assertEqual(raised.exception.errno, errno.EOVERFLOW)
            self.assertEqual(native.call_args_list, [call(123)] * 3)
            command.assert_called_once()
            loader.assert_called_once()


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("GITHUB_ACTIONS") == "true",
                     "native descriptor probe requires Darwin Actions")
class DarwinDescriptorProbe(unittest.TestCase):
    def test_full_sparse_and_released_child_descriptor_table(self):
        # Keep high-numbered descriptors open while freeing every third slot.
        program = """
import os
print("ready", flush=True)
input()
fds = [os.dup(0) for _ in range(10007)]
print(max(fds), flush=True)
input()
for fd in fds[::3]:
    os.close(fd)
print("sparse", flush=True)
input()
for i, fd in enumerate(fds):
    if i % 3:
        os.close(fd)
print("empty", flush=True)
input()
"""
        try:
            self.enterContext(capacity.descriptors(10007, {}))
        except capacity.Unavailable as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as folder, capacity.timeout(30):
            count = capacity.descriptor_counter(Path(folder))
            with subprocess.Popen([sys.executable, "-c", program], text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
                def advance():
                    child.stdin.write("\n")
                    child.stdin.flush()
                    return child.stdout.readline().strip()

                try:
                    self.assertEqual(child.stdout.readline().strip(), "ready")
                    baseline = count(child)
                    self.assertGreater(int(advance()), 10000)
                    self.assertEqual(count(child), baseline + 10007)
                    self.assertEqual(advance(), "sparse")
                    self.assertEqual(count(child), baseline + 10007 - len(range(0, 10007, 3)))
                    self.assertEqual(advance(), "empty")
                    self.assertEqual(count(child), baseline)
                finally:
                    child.kill()

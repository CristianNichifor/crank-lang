"""Small offline contracts for the dedicated Linux scale workflow."""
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

from tools.bench import server_scale as scale


class ScaleTrials(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.output = Path(folder) / "scale.json"
        self.enterContext(patch.dict(os.environ, GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
                                     RUNNER_ENVIRONMENT="github-hosted", RUNNER_OS="Linux", CRANK_SERVER_SCALE="1"))
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.object(scale, "SIZES", (2, 3, 5)))
        self.enterContext(patch.object(scale, "BATCH", 2))
        self.clock = self.enterContext(patch.object(scale, "time"))
        self.clock.monotonic.return_value = 0
        self.clock.sleep.side_effect = lambda seconds: setattr(self.clock.monotonic, "return_value", seconds)
        self.enterContext(patch.object(scale.capacity, "cpu_seconds", return_value=0))
        self.memory = self.enterContext(patch.object(scale, "kernel_memory", return_value={"netns_tcp_inuse": 10}))
        self.enterContext(patch.object(scale.limits, "TRANCHE", 2))
        self.preflight = self.enterContext(patch.object(scale.limits, "preflight"))
        self.preflight.side_effect = lambda size, stage: stage.update(limits={"sources": 2})
        self.recheck = self.enterContext(patch.object(scale.limits, "recheck"))
        self.server = Mock(EMPTY=6)
        self.child = Mock(pid=999, returncode=0)
        self.child.communicate.return_value = (b"", None)
        self.server.served.return_value = nullcontext((self.child, 1234))
        self.build = self.enterContext(patch.object(scale, "build", return_value=nullcontext(self.server)))
        self.enterContext(patch.object(scale.capacity, "host_info", return_value={"sha": "abc"}))
        for name in ("descriptors", "timeout"):
            self.enterContext(patch.object(scale.capacity, name, return_value=nullcontext()))
        self.peers = [Mock() for _ in range(5)]
        self.connect = self.enterContext(patch.object(scale, "connect", side_effect=self.peers))
        self.echo = self.enterContext(patch.object(scale.capacity, "echo_round"))
        self.snapshot = self.enterContext(patch.object(scale, "snapshot"))
        self.snapshot.side_effect = lambda pid: {"descriptors": self.connect.call_count + 6}

    def invoke(self, *args):
        return scale.main(["--output", str(self.output), *args])

    def report(self):
        return json.loads(self.output.read_text(encoding="utf-8"))

    def test_requires_explicit_hosted_linux_dispatch_and_valid_stages(self):
        for key, value in (("CRANK_SERVER_SCALE", "0"), ("GITHUB_ACTIONS", "false"),
                           ("GITHUB_EVENT_NAME", "push"), ("RUNNER_ENVIRONMENT", "self-hosted"),
                           ("RUNNER_OS", "macOS")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(SystemExit):
                self.invoke()
        for sizes in (("3", "2"), ("3", "3"), ("6",)):
            with self.subTest(sizes=sizes), self.assertRaises(SystemExit):
                self.invoke("--sizes", *sizes)
        self.assertFalse(self.output.exists())
        self.build.assert_not_called()

    def test_runner_context_fallback_does_not_override_self_hosted(self):
        os.environ["CRANK_SCALE_RUNNER"] = "github-hosted"
        del os.environ["RUNNER_ENVIRONMENT"]
        self.assertTrue(scale.allowed())
        os.environ["RUNNER_ENVIRONMENT"] = "self-hosted"
        self.assertFalse(scale.allowed())

    def test_one_server_keeps_old_peers_and_verifies_every_slot_again(self):
        self.assertEqual(self.invoke(), 0)
        data = self.report()
        self.assertEqual(data["status"], "passed")
        self.assertEqual(data["server_pid"], 999)
        self.assertEqual([s["replies"] for s in data["stages"]], [2, 3, 5])
        self.assertEqual([c.args[1] for c in self.recheck.call_args_list], [0, 2, 3])
        self.server.served.assert_called_once_with("scale", scale.SECONDS * 1000, 256, 30_000,
                                                   places=5, local="127.0.0.1", ranges=("127.0.0.0/8",))
        self.assertEqual([c.args[:2] for c in self.connect.call_args_list],
                         [(1234, f"127.1.0.{i % 2 + 1}") for i in range(5)])
        self.assertEqual(self.echo.call_args_list, [
            call(self.peers[:2], "2-0"), call(self.peers[:2], "3-0"), call(self.peers[2:3], "3-1"),
            call(self.peers[:2], "5-0"), call(self.peers[2:4], "5-1"), call(self.peers[4:], "5-2"),
            call(self.peers[:2], "5:0"), call(self.peers[2:4], "5:1"), call(self.peers[4:], "5:2"),
        ])
        self.assertEqual(self.server.reset.call_count, 5)
        self.clock.sleep.assert_called_once_with(60)
        first, second, final = data["stages"]
        self.assertNotIn("hold", first)
        self.assertNotIn("hold", second)
        self.assertEqual(final["hold"]["elapsed_ms"], 60_000)
        self.assertEqual(final["hold"]["replies"], 5)
        self.assertEqual(final["hold"]["server"]["descriptors"], 11)
        self.assertEqual(final["hold"]["before_echo"], self.memory.return_value)
        self.assertEqual(data["after_stop"], self.memory.return_value)

    def prepare_turnover(self):
        self.enterContext(patch.object(scale, "SIZES", (6,)))
        self.enterContext(patch.object(scale, "TURNOVER_SIZE", 6))
        self.enterContext(patch.object(scale, "TURNOVER_STRIDE", 3))
        self.peers = [Mock() for _ in range(12)]
        self.connect.side_effect = self.peers
        self.snapshot.side_effect = lambda pid: {"descriptors": 6 + self.connect.call_count - self.server.reset.call_count}

        def poll(ready):
            if not ready():
                raise AssertionError("not released")

        self.server.until.side_effect = poll

    def test_turnover_refills_disjoint_positions_and_checks_all_live_peers_each_time(self):
        self.prepare_turnover()
        self.assertEqual(self.invoke(), 0)
        stage, = self.report()["stages"]
        self.assertEqual((stage["hold"]["replies"], stage["occupied"], stage["replaced"]), (6, 6, 6))
        self.assertEqual([c.args[1] for c in self.recheck.call_args_list], [0, 2, 4, 4, 4, 4])
        self.assertEqual(len(stage["churn"]), 3)
        live = self.peers[:6]
        for offset, wave in enumerate(stage["churn"]):
            self.assertEqual((wave["first"], wave["stride"], wave["target"]), (offset, 3, 2))
            self.assertEqual((wave["released"], wave["responsive"], wave["remaining_descriptors"]), (2, 2, 10))
            self.assertEqual((wave["reconnected"], wave["replies"], wave["occupied"]), (2, 6, 6))
            self.assertEqual(wave["server"]["descriptors"], 12)
            self.assertEqual((wave["release_check_ms"], wave["reconnect_ms"], wave["echo_ms"]), (0, 0, 0))
            start = 6 + offset * 4
            neighbors = [live[(i + 1) % 6] for i in range(offset, 6, 3)]
            self.assertEqual(self.echo.call_args_list[start], call(neighbors, f"live{offset + 1}"))
            for count, index in enumerate(range(offset, 6, 3)):
                new = 6 + offset * 2 + count
                self.assertEqual(self.server.reset.call_args_list[new - 6], call(live[index]))
                self.assertEqual(self.connect.call_args_list[new].args[1], self.connect.call_args_list[index].args[1])
                live[index] = self.peers[new]
            for batch in range(3):
                self.assertEqual(self.echo.call_args_list[start + 1 + batch],
                                 call(live[batch * 2:batch * 2 + 2], f"6{'xyz'[offset]}{batch}"))
        self.assertEqual(self.server.reset.call_args_list[6:], [call(peer) for peer in reversed(live)])

    def test_release_count_mismatch_prevents_reconnect(self):
        self.prepare_turnover()
        self.snapshot.side_effect = None
        self.snapshot.return_value = {"descriptors": 12}
        self.assertEqual(self.invoke(), 1)
        self.assertIn("round 1 release: expected 10 descriptors, observed 12", self.report()["reason"])
        self.assertEqual(self.connect.call_count, 6)
        for peer in self.peers[:6]:
            peer.close.assert_called_once()

    def test_partial_refill_reports_unavailable_and_closes_replacements(self):
        self.prepare_turnover()
        self.connect.side_effect = self.peers[:7] + [scale.capacity.Unavailable("socket limit")]
        self.assertEqual(self.invoke(), 0)
        stage, = self.report()["stages"]
        self.assertEqual(stage["status"], "unavailable")
        self.assertNotIn("occupied", stage)
        self.assertEqual((stage["churn"][0]["reconnected"], stage["replaced"]), (1, 0))
        for peer in self.peers[1:7]:
            peer.close.assert_called_once()
        self.assertIn(call(self.peers[0]), self.server.reset.call_args_list)

    def test_incomplete_turnover_echo_preserves_earlier_waves(self):
        self.prepare_turnover()
        self.echo.side_effect = [None] * 12 + [AssertionError("stale reply")]
        self.assertEqual(self.invoke(), 1)
        stage, = self.report()["stages"]
        self.assertNotIn("occupied", stage)
        first, second = stage["churn"]
        self.assertEqual((first["occupied"], stage["replaced"], second["replies"]), (6, 2, 2))
        self.assertNotIn("occupied", second)
        self.assertIn("stale reply", stage["reason"])

    def test_refill_requires_exact_descriptor_count_after_all_echoes(self):
        self.prepare_turnover()
        self.snapshot.side_effect = [{"descriptors": n} for n in (12, 12, 12, 12, 10, 11, 12)]
        self.assertEqual(self.invoke(), 1)
        stage, = self.report()["stages"]
        self.assertNotIn("occupied", stage)
        self.assertEqual(stage["churn"][0]["replies"], 6)
        self.assertEqual(stage["replaced"], 0)
        self.assertIn("expected 12 server descriptors after full echo, observed 11", stage["reason"])

    def test_partial_second_sweep_does_not_qualify_the_stage(self):
        self.echo.side_effect = [None, None, None, AssertionError("wrong echo")]
        self.assertEqual(self.invoke("--sizes", "3"), 1)
        stage, = self.report()["stages"]
        self.assertEqual(stage["replies"], 3)
        self.assertEqual(stage["hold"]["replies"], 2)
        self.assertNotIn("occupied", stage)
        for peer in self.peers[:3]:
            peer.close.assert_called_once()

    def test_hold_requires_the_full_interval(self):
        self.clock.sleep.side_effect = None
        self.assertEqual(self.invoke("--sizes", "2"), 1)
        self.assertIn("short occupancy hold", self.report()["reason"])
        self.echo.assert_called_once()

    def test_final_descriptor_loss_fails_even_with_correct_echoes(self):
        self.snapshot.side_effect = [{"descriptors": n} for n in (8, 8, 7, 8)]
        self.assertEqual(self.invoke("--sizes", "2"), 1)
        stage, = self.report()["stages"]
        self.assertEqual(stage["hold"]["server"]["descriptors"], 7)
        self.assertNotIn("occupied", stage)

    def test_tranche_measurements_separate_driver_and_server_cpu(self):
        scale.capacity.cpu_seconds.side_effect = [2, 2.01, 3, 3.03, 4, 4.01]
        self.memory.side_effect = [{"sample": index} for index in range(6)]
        with patch.object(os, "times", side_effect=[Mock(user=i, system=i * 2) for i in range(4)]):
            self.assertEqual(self.invoke("--sizes", "3"), 0)
        data = self.report()
        stage, = data["stages"]
        a, b = stage["tranches"]
        self.assertEqual([(t["from"], t["to"]) for t in (a, b)], [(0, 2), (2, 3)])
        self.assertEqual((a["driver_user_ms"], a["driver_system_ms"]), (1000, 2000))
        self.assertEqual((a["server_cpu_ms"], b["server_cpu_ms"]), (10, 30))
        self.assertEqual(stage["hold"]["idle_cpu_ms"], 10)
        readings = [data["before_start"], stage["after_connect"], stage["after_echo"],
                    stage["hold"]["before_echo"], stage["hold"]["after_echo"], data["after_stop"]]
        self.assertEqual([sample["sample"] for sample in readings], list(range(6)))

    def test_blocked_stage_preserves_lower_result_and_checks_larger_limits(self):
        def check(size, stage):
            if size == 3:
                raise scale.capacity.Unavailable("hard limit")
            stage.update(limits={"sources": 1})

        self.preflight.side_effect = check
        self.assertEqual(self.invoke(), 0)
        data = self.report()
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual([s["status"] for s in data["stages"]], ["passed", "unavailable", "skipped"])
        self.assertEqual(self.preflight.call_count, 3)
        self.assertEqual(data["target"], 2)

    def test_no_build_if_nothing_fits(self):
        self.preflight.side_effect = scale.capacity.Unavailable("memory")
        self.assertEqual(self.invoke(), 0)
        self.build.assert_not_called()
        self.assertEqual(self.report()["status"], "unavailable")

    def test_adaptive_ceiling_closes_peers_and_preserves_partial_progress(self):
        self.recheck.side_effect = [None, scale.capacity.Unavailable("memory")]
        self.assertEqual(self.invoke("--sizes", "5"), 0)
        stage, = self.report()["stages"]
        self.assertEqual((stage["status"], stage["connected"], stage["replies"]), ("unavailable", 2, 0))
        for peer in self.peers[:2]:
            peer.close.assert_called_once()

    def test_bad_reply_fails_and_does_not_start_larger_stage(self):
        self.echo.side_effect = [None, None, AssertionError("wrong echo")]
        self.assertEqual(self.invoke(), 1)
        data = self.report()
        self.assertEqual([s["status"] for s in data["stages"]], ["passed", "failed", "skipped"])
        self.assertEqual(data["stages"][1]["replies"], 2)
        self.assertIn("wrong echo", data["reason"])
        for peer in self.peers[:3]:
            peer.close.assert_called_once()

    def test_short_descriptor_reading_cannot_qualify_occupancy(self):
        self.snapshot.side_effect = None
        self.snapshot.return_value = {"descriptors": 7}
        self.assertEqual(self.invoke(), 1)
        self.assertNotIn("occupied", self.report()["stages"][0])

    def test_surplus_server_descriptor_also_fails_occupancy(self):
        self.snapshot.side_effect = None
        self.snapshot.return_value = {"descriptors": 9}
        self.assertEqual(self.invoke(), 1)
        self.assertIn("expected 8 server descriptors after full echo, observed 9", self.report()["reason"])

    def test_unclean_shutdown_fails_the_overall_trial(self):
        self.child.returncode = 1
        self.assertEqual(self.invoke(), 1)
        self.assertIn("unclean server stop", self.report()["reason"])


class ScaleSocket(unittest.TestCase):
    def test_loopback_binding_and_resource_failure_classification(self):
        for code, error in ((errno.EMFILE, scale.capacity.Unavailable), (errno.ECONNREFUSED, ConnectionRefusedError)):
            with self.subTest(code=code), patch.object(scale.socket, "socket") as create:
                peer = create.return_value
                peer.connect.side_effect = OSError(code, "connect")
                with self.assertRaises(error):
                    scale.connect(4321, "127.1.0.2", {"bind_ns": 0, "connect_ns": 0})
                peer.bind.assert_called_once_with(("127.1.0.2", 0))
                peer.connect.assert_called_once_with(("127.0.0.1", 4321))
                peer.close.assert_called_once()


    def test_bind_and_connect_wall_times_are_summed_separately(self):
        timing = {"bind_ns": 10, "connect_ns": 20}
        with patch.object(scale.socket, "socket"), patch.object(scale.time, "monotonic_ns", side_effect=[100, 130, 180]):
            scale.connect(4321, "127.1.0.2", timing)
        self.assertEqual(timing, {"bind_ns": 40, "connect_ns": 70})

    def test_kernel_memory_separates_host_bytes_and_namespace_socket_count(self):
        meminfo = "MemAvailable: 100 kB\nSlab: 32 kB\nSReclaimable: 20 kB\nSUnreclaim: 12 kB"
        sockets = "sockets: used 17\nTCP: inuse 10 orphan 0 tw 0 alloc 15 mem 3"
        with patch.object(scale.limits, "read", side_effect=[meminfo, sockets]), \
                patch.object(os, "sysconf", return_value=4096, create=True):
            result = scale.kernel_memory()
        self.assertEqual(result["netns_tcp_inuse"], 10)
        self.assertEqual(result["host_bytes"], {"MemAvailable": 102400, "Slab": 32768, "SReclaimable": 20480,
                                                 "SUnreclaim": 12288, "tcp_mem": 12288})

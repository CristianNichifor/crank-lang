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
        self.assertEqual(self.connect.call_args_list, [call(1234, f"127.1.0.{i % 2 + 1}") for i in range(5)])
        self.assertEqual(self.echo.call_args_list, [
            call(self.peers[:2], "2-0"), call(self.peers[:2], "3-0"), call(self.peers[2:3], "3-1"),
            call(self.peers[:2], "5-0"), call(self.peers[2:4], "5-1"), call(self.peers[4:], "5-2"),
        ])
        self.assertEqual(self.server.reset.call_count, 5)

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
                    scale.connect(4321, "127.1.0.2")
                peer.bind.assert_called_once_with(("127.1.0.2", 0))
                peer.connect.assert_called_once_with(("127.0.0.1", 4321))
                peer.close.assert_called_once()

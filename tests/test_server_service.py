"""HTTP trial contracts with fake clients, clock and server, without builds or sockets."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from tools.bench import server_service as service


class ServiceClients(unittest.TestCase):
    def test_fragmented_pipeline_is_checked_in_full(self):
        peer = Mock()
        peer.recv.side_effect = [b"a", b"bcd", b"ef"]
        service.receive(peer, b"abcdef")
        self.assertEqual(peer.recv.call_args_list, [call(6), call(5), call(2)])
        for last in (b"", b"df"):
            with self.subTest(last=last), self.assertRaises(AssertionError):
                peer.recv.side_effect = [b"abcd", last]
                service.receive(peer, b"abcdef")

    def test_full_batch_latency_and_missed_ticks_use_the_same_clock(self):
        # A 25 ms batch skips ticks 1 and 2. Tick 3 sees one more batch.
        second = service.SECOND
        times = [0, 25_000_000, 25_000_000, 30_000_000, 32_000_000, second]
        with patch.object(service, "WINDOW_SECONDS", 1), patch.object(service, "exchange") as exchange, \
                patch.object(service.time, "monotonic_ns", side_effect=times), patch.object(service.time, "sleep") as sleep:
            row = service.traffic(0, Mock(), [0], Mock())
        sleep.assert_called_once_with(0.005)
        self.assertEqual(row["verified_replies"], 2 * service.PIPELINE)
        self.assertEqual(row["batches_per_second"], [2])
        self.assertEqual(row["batch_us"], {"p50": 2000, "p95": 25000, "p99": 25000, "p100": 25000})
        self.assertEqual(exchange.call_args.args[1], (service.GET % 0) * service.PIPELINE)
        self.assertEqual(exchange.call_args.args[2], service.oracle.answer(200, service.value(0)) * service.PIPELINE)

    def test_completion_outside_the_window_is_verified_but_cannot_mask_starvation(self):
        with patch.object(service, "WINDOW_SECONDS", 1), patch.object(service, "exchange"), \
                patch.object(service.time, "monotonic_ns", side_effect=[0, service.SECOND]):
            row = service.traffic(1, Mock(), [0], Mock())
        self.assertEqual(row["verified_replies"], 1)
        self.assertEqual(row["batches_per_second"], [0])

    def test_busy_peer_cannot_compensate_for_a_stalled_peer(self):
        def traffic(index, *_):
            counts = [100, 100] if index == 0 else [99, 0]
            return {"peer": index, "verified_replies": sum(counts), "batches_per_second": counts}

        trial = {}
        with patch.object(service, "traffic", traffic), self.assertRaisesRegex(AssertionError, "peer 1"):
            service.sustained([Mock(), Mock()], trial)
        self.assertEqual(trial["verified_replies"], 299)
        self.assertEqual(len(trial["clients"]), 2)

    def test_stop_requires_continue_and_idle_eof_before_finishing_put(self):
        sequence = Mock()
        pending, idle, child = sequence.pending, sequence.idle, sequence.child
        pending.recv.side_effect = [b"HTTP/1.1 100 Continue\r\n\r\n",
                                    service.oracle.answer(201, service.CREATED, close=True), b""]
        idle.recv.return_value = b""
        child.communicate.return_value = (b"", b"")
        child.returncode = 0
        trial = {}
        service.stop(child, [pending, idle], trial)
        names = [entry[0] for entry in sequence.mock_calls]
        self.assertEqual(names, ["pending.sendall", "pending.recv", "child.send_signal", "idle.recv",
                                 "idle.close", "pending.sendall", "pending.recv", "pending.recv",
                                 "pending.close", "child.communicate"])
        self.assertEqual(pending.sendall.call_args, call(service.BODY))
        self.assertEqual(trial["idle_closed"], 1)

    def test_restart_reads_the_final_item_from_the_same_directory(self):
        reader = Mock()
        reader.recv.side_effect = [service.oracle.answer(200, service.value(i)) for i in range(service.CLIENTS)] + [
            service.oracle.answer(200, b'{"finished":false}')]
        writers = [Mock() for _ in range(service.CLIENTS)]
        for writer in writers:
            writer.recv.return_value = service.oracle.answer(201, service.CREATED)
        starts = [nullcontext((Mock(), writers)), nullcontext((Mock(), [reader]))]
        with patch.object(service, "service", side_effect=starts) as launch, patch.object(service, "sustained"), \
                patch.object(service, "stop"):
            with self.assertRaisesRegex(AssertionError, "incorrect HTTP response"):
                service.exercise("program", {})
        first, second = launch.call_args_list
        self.assertEqual(second.args[:2], first.args[:2])
        self.assertEqual(second.args[2:], (1, "--clients", "1"))
        self.assertEqual(reader.sendall.call_count, service.CLIENTS + 1)

    def test_stop_rejects_stray_bytes_and_child_failures(self):
        peer = Mock()
        peer.recv.return_value = b"x"
        with self.assertRaises(AssertionError):
            service.eof(peer)
        for status, out, err in ((1, b"", b""), (0, b"x", b""), (0, b"", b"x")):
            child = Mock(returncode=status)
            child.communicate.return_value = out, err
            with self.subTest(status=status, out=out, err=err), self.assertRaises(AssertionError):
                service.clean_exit(child)


class ServiceReports(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.output = Path(folder) / "report.json"
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.dict(os.environ, GITHUB_ACTIONS="true"))
        self.enterContext(patch.object(service, "host_info", return_value={"sha": "a" * 40}))
        self.enterContext(patch.object(service, "timeout", return_value=nullcontext()))
        self.build = self.enterContext(patch("tests.test_http_service.compile_service"))
        self.exercise = self.enterContext(patch.object(service, "exercise", side_effect=self.success))

    @staticmethod
    def success(program, trial):
        trial.update(verified_replies=16, stop_ms=2, reopened_items=13)

    def invoke(self):
        return service.main(["--output", str(self.output)])

    def report(self):
        return json.loads(self.output.read_text(encoding="utf-8"))

    def test_no_local_exercise(self):
        with patch.dict(os.environ, GITHUB_ACTIONS="false"), self.assertRaises(SystemExit):
            self.invoke()
        self.assertFalse(self.output.exists())
        self.build.assert_not_called()

    def test_build_once_keep_separate_trials(self):
        self.assertEqual(self.invoke(), 0)
        self.build.assert_called_once()
        data = self.report()
        self.assertEqual(data["host"]["sha"], "a" * 40)
        self.assertEqual(data["status"], "passed")
        self.assertEqual([row["trial"] for row in data["trials"]], [1, 2, 3])
        self.assertTrue(all(row["status"] == "passed" for row in data["trials"]))

    def test_failure_retains_the_first_trial(self):
        def exercise(program, trial):
            if trial["trial"] == 2:
                raise TimeoutError("shutdown")
            self.success(program, trial)

        self.exercise.side_effect = exercise
        self.assertEqual(self.invoke(), 1)
        data = self.report()
        self.assertEqual(data["status"], "failed")
        self.assertIn("shutdown", data["reason"])
        self.assertEqual([row["status"] for row in data["trials"]], ["passed", "failed"])
        self.assertEqual(data["trials"][0]["reopened_items"], 13)

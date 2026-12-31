"""Scripted HTTP generator comparison. No sockets, child processes or event loop."""
from contextlib import nullcontext, redirect_stderr
from io import StringIO
import os
import unittest
from unittest.mock import MagicMock, Mock, patch

from tools.bench import server_http_drivers as drivers
from tools.bench import server_http_readers as readers


ENV = dict(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
           CRANK_SERVICE_RUNNER="github-hosted", CRANK_HTTP_READERS="true")


def window(number, count=64):
    processes = drivers.ORDER[number - 1]
    row = {"readers": count, "number": number, "drivers": processes, "status": "passed",
           "verified_before": 100000, "verified_after": 100000,
           "verified_replies": 80 * count, "replies_per_second": 20 * count, "skipped_ticks": 0, "late_replies": 0,
           "latency_us": {"p95": 800 / processes},
           "paced": {"latency_us": {"p95": 1200 / processes}},
           "send_schedule": {"late_us": {"p95": 600 / processes}},
           "generators": [{"readers": count // processes, "verified_replies": 80 * count // processes,
                           "task": {"runqueue_ms": 0.1}, "cpu_ms": 4000 / processes, "core_share": 1 / processes, "rss_bytes": 100}
                          for _ in range(processes)],
           "server_before": {"rss_bytes": 50}, "server_after": {"rss_bytes": 70},
           "service_task": {"cpu_ms": 1200, "runqueue_ms": 2}}
    return row


class DriverTrial(unittest.TestCase):
    def test_explicit_trial_only_and_never_combine_with_service_shards(self):
        args = ["--output", "unused", "--windows", "drivers"]
        with patch.dict(os.environ, ENV, clear=True), patch.object(readers.sys, "platform", "linux"), \
                patch.object(readers.capacity, "publish"), redirect_stderr(StringIO()), patch.object(readers, "run") as run:
            run.side_effect = lambda report, save: report.update(status="passed")
            self.assertEqual(readers.main(args), 0)
            report = run.call_args.args[0]
            self.assertEqual(report["schema"], "crank.http-reader-drivers.v1")
            self.assertEqual(report["stages"], [{"size": 100000, "status": "pending", "windows_per_cohort": 4,
                                                 "compare_drivers": True}])
            for bad in (["--shards", "2"], ["--pairs", "2"]):
                with self.assertRaises(SystemExit):
                    readers.main(args + bad)
            del os.environ["CRANK_HTTP_READERS"]
            with self.assertRaises(SystemExit):
                readers.main(args)
            run.assert_called_once()

    def test_uses_the_same_occupancy_sweep_and_single_service(self):
        stage = {"compare_drivers": True}
        report = {"stages": [stage]}
        with patch.object(readers.capacity, "host_info"), patch.object(readers.capacity, "timeout", return_value=nullcontext()), \
                patch.object(readers, "admit"), patch("tests.test_http_service.compile_service", return_value="program"), \
                patch.object(drivers.occupancy, "sweep") as sweep:
            save = Mock()
            readers.run(report, save)
            sweep.assert_called_once_with("program", [stage], report, save, measure_stage=drivers.measure)

    def test_second_loop_requires_an_extra_wakeup_watch(self):
        for split in (False, True):
            stage = {"compare_drivers": split, "limits": {"epoll_max_user_watches": 101027, "blockers": []}}
            with patch.object(readers.limits, "preflight"):
                if split:
                    with self.assertRaisesRegex(readers.capacity.Unavailable, "combined epoll"):
                        readers.admit(stage)
                else:
                    readers.admit(stage)
            self.assertEqual(stage["limits"]["required_epoll_watches"], 101027 + split)

    def test_identical_global_schedule_and_disjoint_sockets(self):
        for count in readers.READERS:
            peers = {i: Mock() for i in readers.slots(count)}
            one, = drivers.assignments(peers, count, 1)
            left, right = drivers.assignments(peers, count, 2)
            self.assertEqual(one, sorted(left + right))
            self.assertEqual(left, one[::2])
            self.assertEqual(right, one[1::2])
            self.assertEqual([row[-1] for row in one], [n * readers.TICK_NS // count for n in range(count)])
        with self.assertRaises(ValueError):
            drivers.assignments(peers, 1024, 3)

    def test_missed_start_restores_borrowed_socket_mode_before_any_request(self):
        channel, peer = Mock(), Mock()
        channel.recv.return_value = 100
        with patch.object(drivers.asyncio, "get_running_loop"), patch.object(drivers.costs, "counters"), \
                patch.object(drivers.time, "monotonic_ns", return_value=101), self.assertRaisesRegex(TimeoutError, "start"):
            drivers.drive(channel, [(1, peer, 8, 0)]).send(None)
        peer.settimeout.assert_called_once_with(8)
        channel.send.assert_called_once_with(("ready", None))

    def test_worker_deadline_and_failure_diagnostics(self):
        channel = Mock()
        channel.poll.return_value = False
        with self.assertRaisesRegex(TimeoutError, "finished"):
            drivers.receive(channel, "finished")
        channel.poll.return_value = True
        channel.recv.return_value = ("error", "bad response")
        with self.assertRaisesRegex(RuntimeError, "bad response"):
            drivers.receive(channel, "finished")
        channel.recv.side_effect = EOFError()
        with self.assertRaisesRegex(RuntimeError, "exited"):
            drivers.receive(channel, "results")

    def test_cleanup_reaps_worker_on_aborted_window(self):
        context = Mock()
        context.Pipe.return_value = MagicMock(), MagicMock()
        task = context.Process.return_value
        task.is_alive.return_value = True
        with self.assertRaisesRegex(ValueError, "aborted"):
            with drivers.process(context, []):
                raise ValueError("aborted")
        task.kill.assert_called_once()
        task.join.assert_called_once()
        task.close.assert_called_once()

    def test_barrier_precedes_transfer_and_preserves_receipts(self):
        peers = {i: Mock() for i in readers.slots(64)}
        groups = drivers.assignments(peers, 64, 2)
        channels = [Mock(), Mock()]
        sequence = []
        for i, channel in enumerate(channels):
            rows = [({"peer": slot}, [1000] * 80) for slot, *_ in groups[i]]
            channel.recv.side_effect = [("ready", None), ("finished", ((i + 1) * 1_000_000_000, None)), ("results", (50, rows))]
            channel.send.side_effect = lambda value: sequence.append(value)
        row = {"readers": 64, "drivers": 2}
        with patch.object(drivers, "process", side_effect=[nullcontext(c) for c in channels]), \
                patch.object(drivers.costs, "counters", side_effect=[(1, 1, 1), (250000001, 1, 2)]), \
                patch.object(drivers.time, "monotonic_ns", return_value=10):
            results = drivers.traffic(42, peers, row)
        self.assertEqual(sequence, [drivers.LEAD_NS + 10] * 2 + ["collect"] * 2)
        self.assertEqual([client["peer"] for client, _ in results], readers.slots(64))
        self.assertEqual([d["core_share"] for d in row["generators"]], [0.25, 0.5])
        self.assertEqual(row["service_task"]["cpu_ms"], 250)

    def test_pairs_show_busiest_cpu_and_omit_partial_service_totals(self):
        rows = [window(i) for i in range(1, 5)]
        rows[1]["generators"][1].update(core_share=0.9, cpu_ms=3600)
        rows[2]["service_task"] = None
        rows[2]["generators"][0]["task"] = None
        report = drivers.compare(64, rows)
        self.assertEqual([p["first_drivers"] for p in report["pairs"]], [1, 2])
        self.assertEqual(report["pairs"][0]["two"]["driver_headroom_pct"], 10)
        self.assertEqual(report["difference"]["exchange_p95_us"]["median"], -400)
        self.assertEqual(report["difference"]["driver_headroom_pct"], {"min": 10, "median": 30, "max": 50})
        self.assertNotIn("server_task_cpu_ms", report["difference"])
        self.assertNotIn("max_driver_runqueue_ms", report["difference"])
        self.assertEqual(report["pairs"][0]["two"]["max_driver_runqueue_ms"], 0.1)
        for bad in (rows[:-1], rows[::-1], [rows[1], rows[0], *rows[2:]]):
            with self.assertRaises(AssertionError):
                drivers.compare(64, bad)
        rows[1]["generators"][0]["verified_replies"] += 1
        with self.assertRaisesRegex(AssertionError, "receipts"):
            drivers.compare(64, rows)

    def test_misses_are_compared_per_order_and_shortfalls_cannot_disappear(self):
        rows = [window(i) for i in range(1, 5)]
        for row in (rows[0], rows[3]):
            row.update(skipped_ticks=4, verified_replies=5116, replies_per_second=1279)
            row["generators"][0]["verified_replies"] = 5116
        report = drivers.compare(64, rows)
        self.assertTrue(report["fewer_skips_in_both_orders"])
        self.assertTrue(report["all_sends_with_two_drivers"])
        rows[0] = window(1)
        self.assertFalse(drivers.compare(64, rows)["fewer_skips_in_both_orders"])
        for bad in ({"verified_after": 99999}, {"late_replies": 1}, {"skipped_ticks": 1}):
            with self.assertRaisesRegex(AssertionError, "receipts"):
                drivers.observe({**rows[1], **bad})

    def test_previous_cohort_survives_failed_window(self):
        stage = {"size": readers.SIZE}

        def measure(child, peers, row, save):
            if row["readers"] == 256:
                raise AssertionError("incorrect response")
            row.update(window(row["number"]))
        with patch.object(drivers.os, "sched_getaffinity", return_value={0, 1}, create=True), \
                patch.object(drivers.occupancy, "populate"), patch.object(drivers, "measure_window", side_effect=measure), \
                self.assertRaisesRegex(AssertionError, "incorrect response"):
            drivers.measure(Mock(), 5, [], [], stage, Mock())
        self.assertEqual(len(stage["comparisons"]), 1)
        self.assertEqual([w["status"] for w in stage["windows"]], ["passed"] * 4 + ["failed"])
        self.assertIn("incorrect response", stage["windows"][-1]["reason"])

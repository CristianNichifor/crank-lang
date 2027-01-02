"""Scripted HTTP generator comparison. No sockets, child processes or event loop."""
from contextlib import nullcontext, redirect_stderr
from io import StringIO
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from tests.test_http_reader_schedule import finish, MS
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
            rows = []
            for slot, _, _, phase in groups[i]:
                due = drivers.LEAD_NS + 10 + phase
                rows.append(({"peer": slot, "late_send_ticks": 0, "unsent_final_ticks": 0,
                              readers.RAW_START: [phase], readers.RAW_ATTEMPTS: [(due, due, due, due)]},
                             [4_000_000_000]))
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

        for generator in row["generators"]:
            self.assertEqual(generator["schedule"]["exchange_ticks"], 79 * 32)
        self.assertNotIn(readers.RAW_ATTEMPTS, results[0][0])

    def test_wakes_and_skips_reconcile_against_individual_phases(self):
        # The 10 ms opportunity sends at 120, crossing 60 and 110.
        # Its reply at 210 also crosses 160 and 210. The last wake
        # misses all 15 remaining opportunities beginning at 260.
        loop = Mock(sock_sendall=AsyncMock(), sock_recv=AsyncMock(return_value=b"ok"))
        times = [0, 119, 120, 210, 220, 1002, 1003]
        with patch.object(readers.time, "monotonic_ns", side_effect=[x * MS for x in times]), \
                patch.object(readers.http, "WINDOW_SECONDS", 1), patch.object(readers.asyncio, "sleep"):
            result = finish(readers.reader(loop, 0, Mock(), 0, 10 * MS, [(b"A", b"ok")], trace_schedule=True))
            data = drivers.schedule([(0, None, None, 10 * MS)], [result], 0)
        self.assertEqual([data[key] for key in drivers.MISS_COUNTS], [2, 2, 15])
        self.assertEqual(data["final_by_cutoff"], {"timer": 15, "already_late": 0, "after_resume": 0})
        self.assertEqual(data["timer_waits"], 2)
        self.assertEqual(data["timer_late_us"]["p95"], 742000)
        self.assertEqual(data["cutoff_overrun_us"]["p95"], 3000)
        self.assertEqual(data["pre_send_us"]["p95"], 1000)
        self.assertIsNone(data["entry_late_us"])

    def test_prior_phase_overruns_do_not_drop_sends_or_change_counts(self):
        # Phase 49 ms has a one millisecond budget in each 50 ms interval.
        # The first decision meets the boundary exactly. The second beats
        # it by one ns. Neither is a miss. The last wake reaches cutoff.
        origin = 12345678
        phase = 49 * MS
        delays = [MS, MS - 1] + [100] * 77 + [MS]
        dues = [origin + phase + i * readers.TICK_NS for i in range(len(delays))]
        attempts = [(due, due - 100, due + delay - 1, due + delay)
                    for due, delay in zip(dues, delays, strict=True)]
        row = {"late_send_ticks": 0, "unsent_final_ticks": 1, "verified_replies": 79,
               "unsent_final_late_us": 1000, readers.RAW_ATTEMPTS: attempts,
               readers.RAW_START: [start - origin for *_, start in attempts[:-1]]}
        timing = drivers.schedule([(0, None, None, phase)], [(row, [500] * 79)], origin)
        self.assertEqual(timing["final_by_cutoff"]["after_resume"], 1)
        self.assertEqual(row["edge"], dict(earlier_crossings=1, ticks_before_final=0, entry_ns=-100,
                                           resumed_ns=MS - 1, decision_ns=MS))
        self.assertEqual(drivers.edge_state(row, MS), "unsent_final_ticks")
        self.assertEqual([timing[key] for key in drivers.MISS_COUNTS], [0, 0, 1])

    def test_early_reply_consumes_its_tick_and_cutoff_attribution_is_exclusive(self):
        loop = Mock(sock_sendall=AsyncMock(), sock_recv=AsyncMock(return_value=b"ok"))
        for last, reason in (([1000, 1001], "already_late"), ([50, 999, 1000], "after_resume")):
            with self.subTest(reason=reason), patch.object(readers.http, "WINDOW_SECONDS", 1), \
                    patch.object(readers.time, "monotonic_ns", side_effect=[x * MS for x in [0, 7, 8, 9] + last]), \
                    patch.object(readers.asyncio, "sleep"):
                result = finish(readers.reader(loop, 0, Mock(), 0, 10 * MS, [(b"A", b"ok")], trace_schedule=True))
                self.assertEqual(result[0][readers.RAW_ATTEMPTS][1][0], 60 * MS)
                data = drivers.schedule([(0, None, None, 10 * MS)], [result], 0)
                self.assertEqual(data["final_by_cutoff"][reason], 19)
                self.assertEqual(sum(data["final_by_cutoff"].values()), 19)

    def test_lost_attempt_or_mismatched_miss_reason_fails_accounting(self):
        group = [(0, None, None, 0)]
        row = {"late_send_ticks": 0, "unsent_final_ticks": 0, readers.RAW_ATTEMPTS: []}
        with self.assertRaisesRegex(AssertionError, "tick accounting"):
            drivers.schedule(group, [(row, [])], 0)
        end = readers.http.WINDOW_SECONDS * readers.http.SECOND
        row[readers.RAW_ATTEMPTS] = [(0, end, end, end)]
        with self.assertRaisesRegex(AssertionError, "tick accounting"):
            drivers.schedule(group, [(row, [])], 0)

    def test_compare_schedule_requires_all_drivers_and_matching_causes(self):
        row = window(2)
        row["send_schedule"].update(dict.fromkeys(drivers.MISS_COUNTS, 0))
        for i, generator in enumerate(row["generators"]):
            generator["schedule"] = {**dict.fromkeys(drivers.MISS_COUNTS, 0),
                                     "final_by_cutoff": dict.fromkeys(drivers.CUTOFFS, 0),
                                     "timer_late_us": {"p95": i + 1}, "pre_send_us": None}
        reply = drivers.observe(row)
        self.assertEqual(reply["max_driver_timer_late_p95_us"], 2)
        self.assertNotIn("max_driver_pre_send_p95_us", reply)
        first = row["generators"][0]["schedule"]
        first["exchange_ticks"] = 1
        with self.assertRaisesRegex(AssertionError, "miss totals"):
            drivers.observe(row)
        first["exchange_ticks"] = 0
        first["final_by_cutoff"]["timer"] = 1
        with self.assertRaisesRegex(AssertionError, "cutoff totals"):
            drivers.observe(row)
        del row["generators"][0]["schedule"]
        with self.assertRaisesRegex(AssertionError, "incomplete HTTP driver schedules"):
            drivers.observe(row)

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

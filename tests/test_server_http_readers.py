"""Fake sockets and a scripted clock. Never start a listener or event loop."""
from contextlib import redirect_stderr
from io import StringIO
import os
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from tools.bench import server_http_readers as trial


def finish(coroutine):
    """Drive a coroutine whose waits are all immediate test doubles."""
    try:
        coroutine.send(None)
    except StopIteration as result:
        return result.value
    raise AssertionError("unexpected real asynchronous wait")


def results(count):
    return [({"peer": slot, "replies_per_second": [1] * 4, "verified_replies": 4}, [1000] * 4)
            for slot in trial.slots(count)]


def verified(peers, window, field, offset):
    window[field] = len(peers)


def snapshot(cpu=1, rss=100):
    return {"descriptors": trial.SIZE + 5, "cpu_seconds": cpu, "rss_bytes": rss}


class ReaderTrial(unittest.TestCase):
    def test_requires_separate_manual_opt_in(self):
        env = dict(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
                   CRANK_SERVICE_RUNNER="github-hosted", CRANK_HTTP_READERS="true",
                   CRANK_HTTP_OCCUPANCY="true")
        for missing in ("GITHUB_ACTIONS", "GITHUB_EVENT_NAME", "CRANK_SERVICE_RUNNER", "CRANK_HTTP_READERS"):
            with self.subTest(missing=missing), patch.dict(os.environ, env, clear=True), \
                    patch.object(trial.sys, "platform", "linux"), patch.object(trial.capacity, "publish") as save, \
                    redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                os.environ.pop(missing)
                trial.main(["--output", "unused"])
            save.assert_not_called()

    def test_epoll_budget_includes_active_driver_before_build(self):
        stage = {"limits": {"epoll_max_user_watches": 100_002, "blockers": []}}
        with patch.object(trial.capacity, "host_info"), patch.object(trial.limits, "preflight"), \
                patch("tests.test_http_service.compile_service") as compile_service, \
                self.assertRaisesRegex(trial.capacity.Unavailable, "combined epoll"):
            trial.run({"stages": [stage]}, Mock())
        compile_service.assert_not_called()
        self.assertEqual(stage["status"], "unavailable")

    def test_cohorts_are_nested_and_distinct(self):
        previous = set()
        self.assertEqual(trial.SIZE, 100_000)
        self.assertEqual(trial.READERS, (64, 256, 1024))
        for count in trial.READERS:
            cohort = set(trial.slots(count))
            self.assertLess(previous, cohort)
            self.assertEqual(len(cohort), count)
            self.assertLess(max(cohort), trial.SIZE)
            previous = cohort

    def test_fragmented_reads_skip_missed_ticks_and_exclude_late_completion(self):
        peer = Mock()
        peer.gettimeout.return_value = 8
        loop = Mock(sock_sendall=AsyncMock(), sock_recv=AsyncMock(side_effect=[b"a", b"b", b"cd"]))
        # The first response arrives after the 50 and 100 ms opportunities.
        times = [0, 0, 110_000_000, 110_000_000, 150_000_000, 1_001_000_000]
        with patch.object(trial.time, "monotonic_ns", side_effect=times), \
                patch.object(trial.http, "WINDOW_SECONDS", 1), patch.object(trial.asyncio, "sleep") as sleep:
            row, samples = finish(trial.reader(loop, 0, peer, 0, 0, [(b"A", b"ab"), (b"B", b"cd")]))
        self.assertEqual(loop.sock_sendall.await_args_list, [call(peer, b"A"), call(peer, b"B")])
        sleep.assert_awaited_once_with(0.04)
        self.assertEqual(samples, [110_000_000, 851_000_000])
        self.assertEqual(row["replies_per_second"], [1])
        self.assertEqual(row["verified_replies"], 2)
        peer.settimeout.assert_called_once_with(8)

    def test_invalid_or_partial_reply_restores_socket_timeout(self):
        for last in (b"", b"x"):
            loop = Mock(sock_sendall=AsyncMock(), sock_recv=AsyncMock(side_effect=[b"a", last]))
            peer = Mock()
            with patch.object(trial.time, "monotonic_ns", return_value=0), \
                    self.assertRaisesRegex(AssertionError, "reader 7 incorrect HTTP response at byte 1"):
                finish(trial.reader(loop, 7, peer, 0, 0, [(b"A", b"ab")]))
            peer.settimeout.assert_called_once_with(peer.gettimeout.return_value)

    def test_fairness_and_pooled_latency(self):
        window = {"readers": 2}
        data = results(2)
        data[1] = ({"peer": 50_000, "replies_per_second": [2] * 4, "verified_replies": 9}, [2000] * 8 + [9000])
        trial.summarize(window, data)
        self.assertEqual(window["fairness"], {"minimum": 4, "median": 6, "maximum": 8, "weakest_peer": 0,
                                              "minimum_to_median": 4 / 6})
        self.assertEqual(window["verified_replies"], 13)
        self.assertEqual(window["in_window_replies"], 12)
        self.assertEqual(window["replies_per_second"], 3)
        self.assertEqual(window["late_replies"], 1)
        self.assertEqual(window["skipped_ticks"], 147)
        self.assertEqual(window["latency_us"], {"p50": 2, "p95": 9, "p99": 9, "p100": 9})

    def test_missing_peer_stalled_second_and_unverified_totals_fail(self):
        for invalid in ({"peer": 0}, {"replies_per_second": [2, 0, 1, 1]}, {"verified_replies": 5}):
            data = results(2)
            data[-1][0].update(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(AssertionError):
                trial.summarize({"readers": 2}, data)

    def test_recheck_before_each_window_and_keep_earlier_evidence(self):
        stage = {}
        peers = [None] * trial.SIZE
        checks = [None, trial.capacity.Unavailable("memory")]
        with patch.object(trial.occupancy, "populate"), patch.object(trial.occupancy, "verify", side_effect=verified) as verify, \
                patch.object(trial.limits, "recheck", side_effect=checks), \
                patch.object(trial.scale, "snapshot", return_value=snapshot()), \
                patch.object(trial, "traffic", return_value=results(64)), \
                patch.object(trial.asyncio, "run", side_effect=finish), self.assertRaises(trial.capacity.Unavailable):
            trial.measure(Mock(), 5, peers, [], stage, Mock())
        first, second = stage["windows"]
        self.assertEqual(first["status"], "passed")
        self.assertEqual(second["status"], "unavailable")
        self.assertEqual(verify.call_args_list, [call(peers, first, "verified_before", 0),
                                                call(peers, first, "verified_after", 1)])

    def test_only_one_or_eight_windows_per_cohort(self):
        env = dict(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
                   CRANK_SERVICE_RUNNER="github-hosted", CRANK_HTTP_READERS="true")
        with patch.dict(os.environ, env, clear=True), patch.object(trial.sys, "platform", "linux"), \
                patch.object(trial.capacity, "publish"), redirect_stderr(StringIO()), patch.object(trial, "run") as run:
            for args, windows in (([], 1), (["--windows", "8"], 8)):
                trial.main(["--output", "unused", *args])
                self.assertEqual(run.call_args.args[0]["stages"][0]["windows_per_cohort"], windows)
            for invalid in ("0", "2", "9", "100"):
                with self.assertRaises(SystemExit):
                    trial.main(["--output", "unused", "--windows", invalid])
            self.assertEqual(run.call_count, 2)

    def test_repeated_windows_track_distinct_worst_cases(self):
        stage = {"windows_per_cohort": 8}
        peers = [None] * trial.SIZE

        def scripted_results(peers, count):
            rows = results(count)
            number = stage["windows"][-1]["number"]
            if number == 3:
                rows[0][1][:] = [9000] * 4
            if number == 6:
                rows[-1][0].update(replies_per_second=[2] * 4, verified_replies=8)
                rows[-1][1][:] = [1000] * 8
            return rows

        counters = [snapshot(), snapshot(), snapshot(1.25, 99), snapshot(1.5, 120)] * 16
        with patch.object(trial, "READERS", (2, 4)), patch.object(trial.occupancy, "populate") as populate, \
                patch.object(trial.occupancy, "verify", side_effect=verified) as verify, \
                patch.object(trial.limits, "recheck") as recheck, \
                patch.object(trial.scale, "snapshot", side_effect=counters), \
                patch.object(trial, "traffic", side_effect=scripted_results), \
                patch.object(trial.asyncio, "run", side_effect=finish):
            trial.measure(Mock(), 5, peers, [], stage, Mock())
        populate.assert_called_once()
        self.assertEqual(recheck.call_count, 16)
        self.assertEqual(verify.call_count, 32)
        self.assertEqual(stage["status"], "passed")
        self.assertEqual([(w["readers"], w["number"]) for w in stage["windows"]],
                         [(count, n) for count in (2, 4) for n in range(1, 9)])
        first, second = stage["cohorts"]
        self.assertEqual(first["median_window_p99_us"], 1)
        self.assertEqual(first["worst_p99"], {"window": 3, "us": 9})
        self.assertEqual(first["lowest_fairness"]["window"], 6)
        self.assertEqual(first["verified_replies"], 68)
        self.assertEqual(second["verified_replies"], 132)
        self.assertEqual(first["server"], {"cpu_ms": 2000, "max_observed_rss_bytes": 100})
        self.assertEqual(first["driver"], {"cpu_ms": 4000, "max_observed_rss_bytes": 120})
        self.assertEqual(stage["windows"][0]["resources"]["server"]["rss_delta_bytes"], -1)
        for incomplete in (stage["windows"][:7], stage["windows"][1:9], stage["windows"][:7] * 2):
            with self.assertRaisesRegex(AssertionError, "incomplete windows"):
                trial.cohort_summary(2, incomplete, 8)

    def test_last_window_incomplete_occupancy_keeps_earlier_results(self):
        stage = {"windows_per_cohort": 8}
        peers = [None] * trial.SIZE

        def verify(peers, window, field, offset):
            verified(peers, window, field, offset)
            if window["number"] == 8 and field == "verified_after":
                window[field] -= 1

        with patch.object(trial, "READERS", (2,)), patch.object(trial.occupancy, "populate"), \
                patch.object(trial.occupancy, "verify", side_effect=verify), \
                patch.object(trial.limits, "recheck"), patch.object(trial.scale, "snapshot", return_value=snapshot()), \
                patch.object(trial, "traffic", return_value=results(2)), \
                patch.object(trial.asyncio, "run", side_effect=finish), \
                self.assertRaisesRegex(AssertionError, "incomplete HTTP occupancy"):
            trial.measure(Mock(), 5, peers, [], stage, Mock())
        self.assertEqual([w["status"] for w in stage["windows"]], ["passed"] * 7 + ["failed"])
        self.assertEqual(stage["cohorts"], [])

    def test_missing_descriptors_or_decreasing_cpu_rejected(self):
        for fault in ({"descriptors": trial.SIZE - 1}, {"cpu_seconds": 0.9}):
            with self.subTest(fault=fault), self.assertRaises(AssertionError):
                trial.resource_changes({"driver_before": snapshot(), "driver_after": {**snapshot(), **fault}}, "driver")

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
            row, samples = service.traffic(0, Mock(), [0], Mock())
        self.assertEqual(samples, [25_000_000, 2_000_000])
        sleep.assert_called_once_with(0.005)
        self.assertEqual(row["verified_replies"], 2 * service.PIPELINE)
        self.assertEqual(row["batches_per_second"], [2])
        self.assertEqual(row["batch_us"], {"p50": 2000, "p95": 25000, "p99": 25000, "p100": 25000})
        self.assertEqual(exchange.call_args.args[1], (service.GET % 0) * service.PIPELINE)
        self.assertEqual(exchange.call_args.args[2], service.oracle.answer(200, service.value(0)) * service.PIPELINE)

    def test_pressure_substitutes_two_checks_per_second_without_changing_depth(self):
        for index, depth in ((0, 32), (3, 1)):
            times = [tick * 1_000_000 for tick in (0, 1, 10, 12, 20, 23, 1000, 1004, 1010, 1015, 2000)]
            with self.subTest(index=index), patch.object(service, "WINDOW_SECONDS", 2), \
                    patch.object(service, "exchange") as exchange, \
                    patch.object(service.time, "monotonic_ns", side_effect=times):
                peer = Mock()
                row, samples = service.traffic(index, peer, [0], Mock(), 7)
            ordinary = service.GET % index
            answer = service.oracle.answer(200, service.value(index))
            active = call(peer, b"GET /items/active-7 HTTP/1.1\r\nHost: here\r\n\r\n" + ordinary * (depth - 1),
                          service.oracle.answer(200, b'{"active":7}') + answer * (depth - 1))
            tail = call(peer, b"GET /items/tail-7 HTTP/1.1\r\nHost: here\r\n\r\n" + ordinary * (depth - 1),
                        service.oracle.answer(404, service.oracle.said("no such item")) + answer * (depth - 1))
            self.assertEqual(exchange.call_args_list,
                             [active, tail, call(peer, ordinary * depth, answer * depth), active, tail])
            self.assertEqual(row["visibility_us"], [{"active": 1000, "tail": 12000},
                                                    {"active": 4000, "tail": 15000}])
            self.assertEqual(row["verified_replies"], 5 * depth)
            self.assertEqual(samples, [i * 1_000_000 for i in range(1, 6)])
            group = service.extremes_by_depth([{"number": 7, "clients": [row]}])[str(depth)]
            self.assertEqual(group["latest_tail_us"], {"peer": index, "window": 7, "second": 2, "us": 15000})

    def test_pressure_checks_require_both_results_before_the_same_second_ends(self):
        for times in ([0, 1, 10, 1000], [0, 1, 1000]):
            window = {"number": 2}
            with self.subTest(times=times), patch.object(service, "WINDOW_SECONDS", 1), \
                    patch.object(service, "exchange"), \
                    patch.object(service.time, "monotonic_ns", side_effect=[0] + [t * 1_000_000 for t in times]), \
                    self.assertRaisesRegex(AssertionError, "peer 0 second 1 missed tail"):
                service.sustained([Mock()], window)
            row = window["clients"][0]
            self.assertEqual(row["batches_per_second"], [1])
            self.assertEqual(row["visibility_us"][0].get("tail"), 1_000_000 if len(times) == 4 else None)

    def test_early_tail_reports_the_peer_and_interval(self):
        peer = Mock()
        peer.recv.side_effect = [service.oracle.answer(200, b'{"active":3}'), service.oracle.answer(200, b"3")]
        with patch.object(service.time, "monotonic_ns", side_effect=[0, 1, service.TICK_NS]), \
                self.assertRaisesRegex(AssertionError, "peer 4 second 1 tail check failed"):
            service.traffic(4, peer, [0], Mock(), 3)

    def test_completion_outside_the_window_is_verified_but_cannot_mask_starvation(self):
        with patch.object(service, "WINDOW_SECONDS", 1), patch.object(service, "exchange"), \
                patch.object(service.time, "monotonic_ns", side_effect=[0, service.SECOND]):
            row, samples = service.traffic(1, Mock(), [0], Mock())
        self.assertEqual(samples, [service.SECOND])
        self.assertEqual(row["verified_replies"], 1)
        self.assertEqual(row["batches_per_second"], [0])

    def test_progress_in_every_second_can_hide_a_gap_between_fast_batches(self):
        # Both batches take one millisecond, but their completions are
        # separated by nearly the entire two-second window.
        start = 7 * service.SECOND
        times = [start + ms * 1_000_000 for ms in (0, 1, 1998, 1999)]
        with patch.object(service, "WINDOW_SECONDS", 2), patch.object(service, "exchange"), \
                patch.object(service.time, "monotonic_ns", side_effect=times):
            row, samples = service.traffic(3, Mock(), [start], Mock())
        self.assertEqual(samples, [1_000_000, 1_000_000])
        self.assertEqual(row["batches_per_second"], [1, 1])
        self.assertEqual(row["max_gap"], {"offset_us": 1000, "us": 1_998_000})
        short = dict(row, peer=2, max_gap={"offset_us": 0, "us": 50_000})
        groups = service.extremes_by_depth([{"number": 1, "clients": [short]},
                                            {"number": 2, "clients": [short, row]}])
        self.assertEqual(groups["1"]["max_gap"], {"peer": 3, "window": 2, **row["max_gap"]})

    def test_gap_includes_window_edges_and_stops_before_late_completion(self):
        for times, offset in [([0, 800, 1000], 0), ([0, 200, 300, 1500], 200)]:
            with self.subTest(times=times), patch.object(service, "WINDOW_SECONDS", 1), \
                    patch.object(service, "exchange"), \
                    patch.object(service.time, "monotonic_ns", side_effect=[ms * 1_000_000 for ms in times]):
                row, _ = service.traffic(1, Mock(), [0], Mock())
                self.assertEqual(row["max_gap"], {"offset_us": offset * 1000, "us": 800_000})

    def test_busy_peer_cannot_compensate_for_a_stalled_peer(self):
        def traffic(index, *_):
            counts = [100, 100] if index == 0 else [99, 0]
            return {"peer": index, "depth": 1, "verified_replies": sum(counts),
                    "batches_per_second": counts, "batch_us": {"p99": 30}}, [30000] * sum(counts)

        trial = {}
        with patch.object(service, "traffic", traffic), self.assertRaisesRegex(AssertionError, "peer 1"):
            service.sustained([Mock(), Mock()], trial)
        self.assertEqual(trial["verified_replies"], 299)
        self.assertEqual(len(trial["clients"]), 2)
        self.assertEqual(trial["by_depth"]["1"]["min_progress"], {"peer": 1, "second": 2, "batches": 0})

    def test_window_pools_batches_by_depth_without_hiding_an_outlying_peer(self):
        def traffic(index, samples, *_):
            depth = service.PIPELINE if index == 0 else 1
            return {"peer": index, "depth": depth, "verified_replies": len(samples) * depth,
                    "batches_per_second": [len(samples)], "batch_us": service.percentiles(samples)}, samples

        first, second = {"number": 1}, {"number": 2}
        with patch.object(service, "traffic", traffic):
            service.sustained([[8000], [1000] * 99, [90000]], first)
            service.sustained([[9000], [2000] * 97, [30000] * 3], second)
        self.assertEqual(first["by_depth"]["1"]["batch_us"], {"p50": 1, "p95": 1, "p99": 1, "p100": 90})
        self.assertEqual(first["by_depth"]["1"]["verified_batches"], 100)
        self.assertEqual(first["by_depth"]["32"]["verified_batches"], 1)
        self.assertEqual(first["by_depth"]["32"]["batch_us"]["p99"], 8)
        worst = service.extremes_by_depth([first, second])
        self.assertEqual(worst["1"]["max_window_p99_us"], {"window": 2, "us": 30})
        self.assertEqual(worst["1"]["max_peer_p99_us"], {"window": 1, "peer": 2, "us": 90})
        self.assertEqual(worst["32"]["max_window_p99_us"], {"window": 2, "us": 9})

    def test_no_completed_batches_leave_window_latency_unset(self):
        with patch.object(service.time, "monotonic_ns", side_effect=[0, service.WINDOW_SECONDS * service.SECOND]), \
                self.assertRaisesRegex(AssertionError, "peer 0"):
            window = {"number": 1}
            service.sustained([Mock()], window)
        self.assertIsNone(window["by_depth"]["32"]["batch_us"])
        self.assertEqual(window["by_depth"]["32"]["verified_batches"], 0)
        self.assertEqual(window["by_depth"]["32"]["max_gap"],
                         {"peer": 0, "window": 1, "offset_us": 0, "us": service.WINDOW_SECONDS * 1_000_000})
        self.assertNotIn("max_window_p99_us", service.extremes_by_depth([window])["32"])

    def test_slowest_peer_and_lowest_progress_can_come_from_different_windows(self):
        def client(peer, depth, counts, latency):
            return {"peer": peer, "depth": depth, "batches_per_second": counts, "batch_us": {"p99": latency}}

        windows = [
            {"number": 1, "clients": [client(0, 32, [8, 3], 500), client(1, 1, [9, 6], 20),
                                      client(2, 1, [9, 9], 90)]},
            {"number": 2, "clients": [client(0, 32, [9, 9], 600), client(1, 1, [2, 8], 30),
                                      client(2, 1, [9, 8], 90)]},
        ]
        self.assertEqual(service.extremes_by_depth(windows), {
            "1": {"min_progress": {"window": 2, "peer": 1, "second": 1, "batches": 2},
                  "max_peer_p99_us": {"window": 1, "peer": 2, "us": 90}},
            "32": {"min_progress": {"window": 1, "peer": 0, "second": 2, "batches": 3},
                   "max_peer_p99_us": {"window": 2, "peer": 0, "us": 600}},
        })

    def test_no_samples_preserves_zero_progress_without_inventing_latency(self):
        row = {"peer": 0, "depth": 32, "batches_per_second": [0], "batch_us": None}
        self.assertEqual(service.extremes_by_depth([{"clients": [row]}]),
                         {"32": {"min_progress": {"peer": 0, "second": 1, "batches": 0}}})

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

    def test_pressure_restart_checks_large_value_and_every_marker(self):
        for wrong in (None, "tail", "active"):
            with self.subTest(wrong=wrong):
                reader = Mock()
                child = Mock(returncode=0)
                child.communicate.return_value = b"", b""
                items = [service.value(i) for i in range(service.CLIENTS)]
                items.extend([service.BODY, service.SLOW_BODY, b"1", b"1" if wrong == "tail" else b"2",
                              b'{"active":1}', b'{"active":1}' if wrong == "active" else b'{"active":2}'])
                reader.recv.side_effect = [service.oracle.answer(200, item) for item in items] + [b""]
                report = {"expected_windows": 2}
                launches = nullcontext((child, [reader]))
                with patch.object(service, "run_windows") as run, patch.object(service, "service", return_value=launches) as launch:
                    if wrong:
                        with self.assertRaisesRegex(AssertionError, "incorrect HTTP response"):
                            service.backpressure("program", report, Mock())
                        self.assertNotIn("reopened_items", report)
                    else:
                        service.backpressure("program", report, Mock())
                        self.assertEqual(report["reopened_items"], service.CLIENTS + 6)
                self.assertEqual(run.call_args.args[:2], launch.call_args.args[:2])
                paths = [entry.args[0].split()[1] for entry in reader.sendall.call_args_list]
                expected = [b"/items/large", b"/items/tail-1", b"/items/tail-2"]
                if wrong != "tail":
                    expected.extend([b"/items/active-1", b"/items/active-2"])
                self.assertEqual(paths[-len(expected):], expected)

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


class SlowReader(unittest.TestCase):
    def setUp(self):
        self.peer = Mock()
        self.writer = Mock()
        self.slow = Mock()
        self.enterContext(patch.object(service, "SLOW_REPLIES", 2))
        self.enterContext(patch.object(service, "SLOW_BODY", b'"tiny"'))
        self.window = {"number": 2}
        self.missing = service.oracle.answer(404, service.oracle.said("no such item"))
        self.present = service.oracle.answer(200, b"2")
        self.reply = service.oracle.answer(200, service.SLOW_BODY)
        self.created = service.oracle.answer(201, service.CREATED)
        self.active = service.oracle.answer(200, b'{"active":2}')
        self.writer.recv.return_value = self.created
        self.peer.recv.side_effect = [self.missing, self.active, self.missing, self.present]
        self.slow.recv.side_effect = [b"H", self.reply, self.reply, self.created]
        self.sustained = self.enterContext(patch.object(service, "sustained"))

    def run_window(self):
        service.pressure_window([self.peer, self.writer], self.slow, self.window)

    def test_tail_is_probed_on_both_sides_of_the_window_before_any_drain(self):
        def progress(peers, window):
            self.slow.recv.assert_called_once_with(1, service.socket.MSG_PEEK)
            self.assertTrue(window["pending_before"])
            self.writer.recv.assert_called_once_with(len(self.created))
            self.assertIn(b"PUT /items/active-2 ", self.writer.sendall.call_args.args[0])
            self.assertNotIn("active_visible_before_drain", window)
            self.assertNotIn("pending_after", window)

        self.sustained.side_effect = progress
        self.run_window()
        request = self.slow.sendall.call_args.args[0]
        self.assertEqual(request.count(b"GET /items/large "), 2)
        self.assertLess(request.rindex(b"GET "), request.index(b"PUT /items/tail-2 "))
        self.assertEqual(self.window["drained_replies"], 2)
        self.assertEqual(self.window["drained_get_bytes"], len(self.reply) * 2)
        self.assertTrue(self.window["pending_after"])
        self.assertTrue(self.window["visible_after_drain"])
        self.assertEqual(self.peer.sendall.call_count, 4)
        self.assertIn(b"GET /items/active-2 ", self.peer.sendall.call_args_list[1].args[0])
        self.assertTrue(self.window["active_visible_before_drain"])
        self.assertGreaterEqual(self.window["active_put_us"], 0)

    def test_refused_active_write_fails_before_the_timed_reads(self):
        self.writer.recv.return_value = self.missing
        with self.assertRaisesRegex(AssertionError, "incorrect HTTP response"):
            self.run_window()
        self.sustained.assert_not_called()
        self.assertNotIn("active_put_us", self.window)
        self.slow.recv.assert_called_once_with(1, service.socket.MSG_PEEK)

    def test_stale_active_value_fails_before_drain(self):
        self.peer.recv.side_effect = [self.missing, service.oracle.answer(200, b'{"active":1}')]
        with self.assertRaisesRegex(AssertionError, "incorrect HTTP response"):
            self.run_window()
        self.assertIn("active_put_us", self.window)
        self.assertNotIn("active_visible_before_drain", self.window)
        self.slow.recv.assert_called_once_with(1, service.socket.MSG_PEEK)

    def test_immediate_eof_prevents_a_false_progress_result(self):
        self.slow.recv.side_effect = [b""]
        with self.assertRaisesRegex(AssertionError, "slow reader"):
            self.run_window()
        self.sustained.assert_not_called()

    def test_early_commit_or_dropped_tail_fails_the_window(self):
        for answers in ([self.present], [self.missing, self.active, self.present],
                        [self.missing, self.active, self.missing, self.missing]):
            self.slow.recv.side_effect = [b"H", self.reply, self.reply, self.created]
            self.peer.recv.side_effect = answers
            with self.subTest(answers=answers), self.assertRaisesRegex(AssertionError, "incorrect HTTP response"):
                self.run_window()

    def test_short_drain_preserves_the_number_of_verified_replies(self):
        self.slow.recv.side_effect = [b"H", self.reply, b""]
        with self.assertRaisesRegex(AssertionError, "incorrect HTTP response"):
            self.run_window()
        self.assertEqual(self.window["drained_replies"], 1)
        self.assertNotIn("visible_after_drain", self.window)

    def test_repeated_windows_share_connections_and_preserve_failed_window(self):
        scenario = {"expected_windows": 3, "windows": []}
        checkpoint = Mock()
        peers = [Mock() for _ in range(service.CLIENTS + 1)]

        def run(active, slow, window):
            self.assertEqual(active, peers[:-1])
            self.assertIs(slow, peers[-1])
            window["by_depth"] = {"32": {"batch_us": {"p99": 80 * window["number"]}}}
            if window["number"] == 2:
                raise TimeoutError("stalled")
            window.update(verified_replies=300, drained_get_bytes=100,
                          clients=[{"peer": 0, "depth": 32, "batches_per_second": [9], "batch_us": {"p99": 80}}])

        with patch.object(service, "service", return_value=nullcontext((Mock(), peers))) as launch, \
                patch.object(service, "exchange"), patch.object(service, "pressure_window", run), \
                redirect_stdout(StringIO()), self.assertRaises(TimeoutError):
            service.backpressure("program", scenario, checkpoint)
        launch.assert_called_once()
        self.assertEqual(checkpoint.call_count, 3)
        self.assertEqual(scenario["worst_by_depth"]["32"]["max_peer_p99_us"], {"window": 1, "peer": 0, "us": 80})
        self.assertEqual(scenario["worst_by_depth"]["32"]["max_window_p99_us"], {"window": 1, "us": 80})
        self.assertEqual(scenario["fairness_by_depth"]["32"]["windows"], 1)
        self.assertEqual([row["status"] for row in scenario["windows"]], ["passed", "failed"])


class Turnover(unittest.TestCase):
    def test_first_read_includes_replacement_time_and_requires_the_right_value(self):
        peer = Mock()
        peer.recv.return_value = service.oracle.answer(200, service.value(0))
        clock = Mock(side_effect=[0, 3_000_000, service.SECOND])

        def replace():
            self.assertEqual(clock.call_count, 1)
            return peer

        with patch.object(service, "WINDOW_SECONDS", 1), patch.object(service.time, "monotonic_ns", clock):
            row, samples = service.traffic(12, None, [0], Mock(), replace=replace)
        peer.sendall.assert_called_once_with(service.GET % 0)
        self.assertEqual(samples, [3_000_000])
        self.assertEqual(row["batches_per_second"], [1])

    def test_replacements_have_separate_latency_and_progress(self):
        for count in (0, 1):
            def traffic(index, peer, start, ready, number, replace=None, tick_ns=service.TICK_NS):
                self.assertIsNone(number)
                samples = [90_000] if replace else [1000]
                return {"depth": 1, "peer": index, "verified_replies": 1,
                        "batches_per_second": [count if replace else 1],
                        "batch_us": service.percentiles(samples)}, samples

            window = {"number": 1}
            expected = nullcontext() if count else self.assertRaisesRegex(AssertionError, "no verified replacement")
            with self.subTest(count=count), patch.object(service, "traffic", traffic), expected:
                service.sustained([Mock()], window, Mock())
            self.assertEqual(window["by_depth"]["1"]["batch_us"]["p99"], 1)
            self.assertEqual(window["turnover"]["batch_us"]["p99"], 90)
            self.assertEqual(window["verified_replies"], 1)

    def test_incomplete_occupancy_records_only_verified_peers(self):
        window = {}
        with patch.object(service, "exchange", side_effect=[None, AssertionError("short reply")]), \
                self.assertRaisesRegex(AssertionError, "short reply"):
            service.confirm_occupancy([Mock(), Mock(), Mock()], window, "verified_before")
        self.assertEqual(window["verified_before"], 1)

    def test_linux_replacement_tick_skips_late_rounds(self):
        times = [0, 3_000_000, 3_000_000, 5_000_000, 6_000_000, service.SECOND]
        with patch.object(service, "WINDOW_SECONDS", 1), patch.object(service, "exchange"), \
                patch.object(service.time, "monotonic_ns", side_effect=times), patch.object(service.time, "sleep") as sleep:
            row, _ = service.traffic(12, None, [0], Mock(), replace=Mock(), tick_ns=service.LINUX_REPLACE_NS)
        sleep.assert_called_once_with(0.002)
        self.assertEqual(row["verified_replies"], 2)

    def test_fairness_tracks_readers_across_windows_without_late_batches_or_replacements(self):
        def client(peer, count):
            depth = 1 if peer else 32
            return {"peer": peer, "depth": depth, "batches_per_second": [1, count - 1],
                    "batch_us": {"p99": peer * count},
                    "verified_replies": (count + 1) * depth}

        windows = [
            {"number": 1, "clients": [client(0, 7), client(1, 4), client(2, 8), client(3, 10)], "turnover": client(4, 99)},
            {"number": 2, "clients": [client(3, 10), client(1, 6), client(0, 7), client(2, 12)], "turnover": client(4, 99)},
        ]
        groups = service.reader_fairness(windows)
        for group in groups.values():
            for reader in group["readers"]:
                self.assertEqual(reader.pop("min_progress"), {"window": 1, "second": 1, "batches": 1})
        self.assertEqual(groups["1"], {"windows": 2, "median_batches": 20, "readers": [
            {"peer": 1, "median_window_p99_us": 5, "batches": 10, "windows_below_median": 2, "ratio_to_median": 0.5},
            {"peer": 2, "median_window_p99_us": 20, "batches": 20, "windows_below_median": 0, "ratio_to_median": 1.0},
            {"peer": 3, "median_window_p99_us": 30, "batches": 20, "windows_below_median": 0, "ratio_to_median": 1.0},
        ]})
        self.assertEqual(groups["32"]["readers"], [
            {"peer": 0, "median_window_p99_us": 0, "batches": 14, "windows_below_median": 0, "ratio_to_median": None}])

    def test_equal_reader_totals_can_hide_different_pauses_during_rotation(self):
        def client(peer, counts, gap):
            return {"peer": peer, "depth": 1, "batches_per_second": counts, "batch_us": {"p99": 5},
                    "max_gap": {"offset_us": 50, "us": gap}}

        scenario = {"windows": []}
        for number, rows, fresh in [
            (1, [client(1, [5, 5], 30), client(2, [4, 6], 12)], client(3, [8, 7], 90)),
            (2, [client(2, [5, 5], 16), client(1, [9, 1], 20)], client(3, [2, 9], 40)),
        ]:
            window = {"number": number, "clients": rows, "turnover": fresh}
            scenario["windows"].append(window)
            service.complete_window(scenario, window, Mock())
        first, second = scenario["fairness_by_depth"]["1"]["readers"]
        self.assertEqual(first["batches"], second["batches"])
        self.assertEqual(first["min_progress"], {"window": 2, "second": 2, "batches": 1})
        self.assertEqual(first["max_gap"], {"window": 1, "offset_us": 50, "us": 30})
        self.assertEqual(second["min_progress"], {"window": 1, "second": 1, "batches": 4})
        self.assertEqual(second["max_gap"], {"window": 2, "offset_us": 50, "us": 16})
        self.assertEqual(scenario["replacement_progress"], {
            "min_progress": {"window": 2, "second": 1, "batches": 2},
            "max_gap": {"window": 1, "offset_us": 50, "us": 90}})

    def test_idle_ring_is_verified_on_both_sides_of_each_window(self):
        old = [Mock(), Mock()]
        fresh = [Mock(), Mock(), Mock()]
        for peer in old + fresh:
            peer.recv.return_value = b""
        peers = [Mock() for _ in range(service.CLIENTS)] + old
        scenario = {"expected_windows": 2, "connections": len(peers), "windows": []}
        checkpoint = Mock()

        def run(active, window, replace):
            self.assertEqual(active, peers[:service.CLIENTS])
            for _ in range(window["number"]):
                replace()
            window.update(clients=[{"peer": 1, "depth": 1, "batches_per_second": [3], "batch_us": {"p99": 1}}],
                          turnover={"verified_replies": window["number"], "batches_per_second": [window["number"]],
                                    "batch_us": {"p99": 30}})

        with patch.object(service, "service", return_value=nullcontext((Mock(), peers))), \
                patch.object(service, "exchange") as exchange, patch.object(service, "sustained", run), \
                patch.object(service.socket, "create_connection", side_effect=fresh), \
                patch.object(service, "stop") as stop, patch.object(service, "reopen") as reopen, \
                redirect_stdout(StringIO()):
            service.turnover("program", scenario, checkpoint)
        between = [fresh[0], old[1]]
        probes = []
        for ring in (old, between, between, [fresh[2], fresh[1]]):
            probes.extend(call(peer, service.GET % i, service.oracle.answer(200, service.value(i)))
                          for i, peer in enumerate(peers[:service.CLIENTS]))
            probes.extend(call(peer, service.GET % 0, service.oracle.answer(200, service.value(0))) for peer in ring)
        for window in scenario["windows"]:
            self.assertEqual(window["verified_before"], len(peers))
            self.assertEqual(window["verified_after"], len(peers))
        self.assertEqual(exchange.call_args_list[service.CLIENTS:], probes)
        self.assertEqual([row["status"] for row in scenario["windows"]], ["passed", "passed"])
        self.assertEqual(checkpoint.call_count, 4)
        self.assertEqual(scenario["fairness_by_depth"]["1"]["median_batches"], 6)
        self.assertEqual(scenario["verified_replacements"], 3)
        self.assertEqual(scenario["distinct_replaced"], 2)
        stop.assert_called_once()
        reopen.assert_called_once()

    def test_replacements_rotate_without_leaving_open_sockets_after_failure(self):
        readers = [Mock() for _ in range(service.CLIENTS)]
        old = [Mock(), Mock()]
        fresh = [Mock(), Mock(), Mock()]
        for peer in old + fresh:
            peer.recv.return_value = b""
        peers = readers + old
        scenario = {"expected_windows": 1, "connections": len(peers), "windows": []}

        def run(active, window, replace):
            self.assertEqual(active, readers)
            for socket in fresh:
                self.assertIs(replace(), socket)
            self.assertEqual(peers[service.CLIENTS:], [fresh[2], fresh[1]])
            raise TimeoutError("late response")

        with patch.object(service, "service", return_value=nullcontext((Mock(), peers))), \
                patch.object(service, "exchange") as exchange, patch.object(service, "sustained", run), \
                patch.object(service.socket, "create_connection", side_effect=fresh), self.assertRaises(TimeoutError):
            service.turnover("program", scenario, Mock())
        self.assertEqual(exchange.call_count, service.CLIENTS + len(peers))
        self.assertEqual(scenario["windows"][0]["status"], "failed")
        for peer in old + fresh:
            peer.close.assert_called_once()
        for peer in old + fresh[:1]:
            peer.shutdown.assert_called_once_with(service.socket.SHUT_WR)
            peer.recv.assert_called_once_with(1)


class ServiceReports(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.output = Path(folder) / "report.json"
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.dict(os.environ, GITHUB_ACTIONS="true"))
        self.enterContext(patch.object(service, "host_info", return_value={"sha": "a" * 40}))
        self.enterContext(patch.object(service, "timeout", return_value=nullcontext()))
        self.pressure = self.enterContext(patch.object(service, "backpressure"))
        self.turnover = self.enterContext(patch.object(service, "turnover"))
        self.build = self.enterContext(patch("tests.test_http_service.compile_service"))
        self.exercise = self.enterContext(patch.object(service, "exercise", side_effect=self.success))

    @staticmethod
    def success(program, trial):
        trial.update(verified_replies=16, stop_ms=2, reopened_items=13)

    def invoke(self, *args):
        return service.main(["--output", str(self.output), *args])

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
        self.assertEqual(data["backpressure"]["expected_windows"], 1)
        self.pressure.assert_called_once()
        self.turnover.assert_called_once()
        self.assertEqual(data["turnover"]["connections"], 128)
        self.assertNotIn("extended_turnover", data)
        self.assertEqual(data["status"], "passed")
        self.assertEqual([row["trial"] for row in data["trials"]], [1, 2, 3])
        self.assertTrue(all(row["status"] == "passed" for row in data["trials"]))

    @patch.object(service.sys, "platform", "darwin")
    def test_extended_turnover_keeps_baseline_and_requires_a_complete_rotation(self):
        def run(program, scenario, checkpoint):
            scenario.update(distinct_replaced=scenario["connections"] - service.CLIENTS,
                            reopened_items=13, idle_closed=scenario["connections"] - 1)

        self.turnover.side_effect = run
        with patch.object(service, "descriptors", return_value=nullcontext()) as limits:
            self.assertEqual(self.invoke("--sustained"), 0)
        data = self.report()
        self.assertEqual(data["turnover"]["connections"], 128)
        self.assertEqual(data["turnover"]["status"], "passed")
        stage = data["extended_turnover"]
        self.assertEqual(stage["connections"], 1000)
        self.assertEqual(stage["expected_windows"], 8)
        self.assertEqual(stage["status"], "passed")
        self.assertEqual(stage["distinct_replaced"], 988)
        self.assertEqual(stage["reopened_items"], 13)
        self.assertEqual(stage["idle_closed"], 999)
        limits.assert_called_once_with(1000, stage)
        self.assertEqual(self.turnover.call_count, 2)
        self.assertNotIn("linux_turnover", data)

    @patch.object(service.sys, "platform", "linux")
    def test_linux_sustained_requires_full_ten_thousand_and_preserves_smaller_runs(self):
        def preflight(size, scenario):
            self.assertEqual(size, 10_000)
            scenario["limits"] = {"blockers": [], "usable_ports": 28_000, "conntrack_available": None}

        def run(program, scenario, checkpoint):
            count = scenario["connections"]
            scenario.update(distinct_replaced=count - service.CLIENTS, idle_closed=count - 1, reopened_items=13)

        self.turnover.side_effect = run
        with patch.object(service, "descriptors", return_value=nullcontext()) as limits, \
                patch.object(service.server_scale_limits, "preflight", preflight):
            self.assertEqual(self.invoke("--sustained"), 0)
        data = self.report()
        stage = data["linux_turnover"]
        self.assertEqual(stage["status"], "passed")
        self.assertEqual(stage["distinct_replaced"], 9988)
        self.assertEqual(stage["idle_closed"], 9999)
        self.assertEqual(stage["reopened_items"], 13)
        self.assertEqual(stage["limits"]["http_port_budget"], 22800)
        self.assertEqual(stage["replacement_tick_ns"], 2_500_000)
        self.assertEqual([entry.args[0] for entry in limits.call_args_list], [1000, 10_000])
        self.assertEqual(data["extended_turnover"]["status"], "passed")

    def test_long_turnover_requires_manual_hosted_linux(self):
        for platform, event, host in [("darwin", "workflow_dispatch", "github-hosted"),
                                      ("linux", "pull_request", "github-hosted"),
                                      ("linux", "workflow_dispatch", "self-hosted")]:
            with self.subTest(platform=platform, event=event, host=host), \
                    patch.object(service.sys, "platform", platform), \
                    patch.dict(os.environ, GITHUB_EVENT_NAME=event, CRANK_SERVICE_RUNNER=host), \
                    self.assertRaises(SystemExit):
                self.invoke("--long-turnover")
        self.build.assert_not_called()

    @staticmethod
    def long_receipt(program, stage, checkpoint):
        stage.update(distinct_replaced=stage["connections"] - 12, idle_closed=stage["connections"] - 1,
                     reopened_items=13)
        if stage["connections"] == 10_000:
            for number in range(1, 33):
                stage["windows"].append({
                    "number": number, "status": "passed", "verified_before": 10_000, "verified_after": 10_000,
                    "clients": [{"peer": i, "batches_per_second": [20 if i == 0 else 100] * 4} for i in range(12)],
                    "turnover": {"peer": 12, "batches_per_second": [100] * 4}})

    @patch.object(service.sys, "platform", "linux")
    @patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", CRANK_SERVICE_RUNNER="github-hosted")
    def test_long_turnover_preserves_budget_and_smaller_trials(self):
        def preflight(size, scenario):
            scenario["limits"] = {"blockers": [], "usable_ports": 22_800, "conntrack_available": 22_800}

        self.turnover.side_effect = self.long_receipt
        with patch.object(service, "descriptors", return_value=nullcontext()), \
                patch.object(service.server_scale_limits, "preflight", preflight):
            self.assertEqual(self.invoke("--long-turnover"), 0)
        data = self.report()
        self.assertNotIn("linux_turnover", data)
        self.assertEqual(data["extended_turnover"]["expected_windows"], 8)
        stage = data["long_turnover"]
        self.assertEqual(stage["status"], "passed")
        self.assertEqual(stage["expected_windows"], 32)
        self.assertEqual(stage["replacement_tick_ns"], 10_000_000)
        self.assertEqual(stage["limits"]["http_port_budget"], 22_800)

    def test_long_turnover_rejects_missing_progress_coverage_and_restart(self):
        with patch.object(service, "linux_turnover"):
            for reason, damage in [
                ("incomplete long", lambda s: s["windows"].pop()),
                ("occupancy", lambda s: s["windows"][-1].update(verified_after=9999)),
                ("reader set", lambda s: s["windows"][-1]["clients"][3].update(peer=4)),
                ("peer 3", lambda s: s["windows"][-1]["clients"][3].update(batches_per_second=[100, 0, 100, 100])),
                ("peer 12", lambda s: s["windows"][-1]["turnover"]["batches_per_second"].pop()),
                ("shutdown", lambda s: s.update(idle_closed=9998)),
                ("restart", lambda s: s.update(reopened_items=12)),
            ]:
                stage = {"connections": 10_000, "windows": []}
                self.long_receipt(None, stage, None)
                damage(stage)
                with self.subTest(reason=reason), self.assertRaisesRegex(AssertionError, reason):
                    service.long_turnover(None, stage, None)

    @patch.object(service.sys, "platform", "linux")
    def test_linux_preflight_blocks_insufficient_turnover_room_before_opening(self):
        for ports, tracking in ((22799, None), (28232, 22799)):
            def preflight(size, scenario):
                scenario["limits"] = {"blockers": [], "usable_ports": ports, "conntrack_available": tracking}

            with self.subTest(ports=ports), patch.object(service, "extended_turnover") as baseline, \
                    patch.object(service.server_scale_limits, "preflight", preflight):
                self.assertEqual(self.invoke("--sustained"), 1)
                baseline.assert_called_once()
                data = self.report()
                self.assertEqual(data["linux_turnover"]["status"], "unavailable")
                self.assertEqual(data["extended_turnover"]["status"], "passed")
                self.assertIn("need 22800", data["reason"])

    def test_missing_one_replacement_fails_only_the_extended_stage(self):
        def run(program, scenario, checkpoint):
            scenario["distinct_replaced"] = 987

        self.turnover.side_effect = run
        with patch.object(service, "descriptors", return_value=nullcontext()):
            self.assertEqual(self.invoke("--sustained"), 1)
        data = self.report()
        self.assertEqual(data["turnover"]["status"], "passed")
        self.assertEqual(data["extended_turnover"]["status"], "failed")
        self.assertIn("987 of 988", data["reason"])

    def test_descriptor_ceiling_does_not_run_or_credit_the_extended_tier(self):
        with patch.object(service, "descriptors", side_effect=service.Unavailable("hard limit")):
            self.assertEqual(self.invoke("--sustained"), 1)
        data = self.report()
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["turnover"]["status"], "passed")
        self.assertEqual(data["extended_turnover"]["status"], "unavailable")
        self.assertEqual(data["extended_turnover"]["windows"], [])
        self.assertIn("hard limit", data["reason"])
        self.turnover.assert_called_once()

    def test_turnover_failure_keeps_completed_pressure_results(self):
        self.turnover.side_effect = TimeoutError("replacement")
        self.assertEqual(self.invoke("--sustained"), 1)
        data = self.report()
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["backpressure"]["status"], "passed")
        self.assertEqual(data["turnover"]["status"], "failed")
        self.assertEqual(data["turnover"]["expected_windows"], 8)
        self.assertIn("replacement", data["reason"])

    def test_sustained_failure_keeps_ordinary_trials_but_fails_report(self):
        self.pressure.side_effect = TimeoutError("slow reader")
        self.assertEqual(self.invoke("--sustained"), 1)
        data = self.report()
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["backpressure"]["expected_windows"], 8)
        self.assertEqual(data["backpressure"]["status"], "failed")
        self.assertEqual(len(data["trials"]), 3)
        self.assertIn("slow reader", data["reason"])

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

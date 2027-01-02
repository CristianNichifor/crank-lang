"""Offline checks for the manual Winsock echo trial."""
import ctypes
import json
import os
from pathlib import Path
import socket
from threading import Barrier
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
        self.report = {"windows": [], "passed": False, "requested_windows": 2, "arrivals": 1, "round_seconds": 0}
        self.clients = [client() for _ in range(4)]
        self.replace(churn, "SLOTS", 2)
        self.replace(churn, "ROUNDS", (2,))
        self.connect = self.replace(churn.socket, "create_connection", Mock(side_effect=self.clients))
        self.ended = self.replace(churn._listen, "ended", Mock(side_effect=self.stop))
        self.close = self.replace(churn._listen, "close_server_event", Mock())
        self.read_memory = churn.memory
        self.memory = self.replace(churn, "memory", Mock(side_effect=[
            {"working_set_bytes": 4, "peak_working_set_bytes": n, "private_committed_bytes": 14} for n in range(5, 9)]))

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
        self.assertNotIn("boundary", self.report["windows"][0])
        self.assertEqual(self.report["drained_private_quarter_medians_bytes"]["change"], 0)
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

    def test_extended_windows_counters(self):
        def counters(handle, pointer, size):
            self.assertEqual(handle, 81)
            self.assertEqual(size, 8 + 9 * ctypes.sizeof(ctypes.c_size_t))
            fields = (ctypes.c_size_t * 9).from_address(ctypes.addressof(pointer._obj) + 8)
            fields[0], fields[1], fields[8] = 8192, 4096, private
            return 1

        def handles(handle, pointer):
            self.assertEqual(handle, 81)
            pointer._obj.value = 516
            return 1

        self.child._handle = 81
        kernel = Mock()
        kernel.K32GetProcessMemoryInfo.side_effect = counters
        kernel.GetProcessHandleCount.side_effect = handles
        with patch.object(ctypes, "WinDLL", return_value=kernel, create=True):
            private = 32768
            self.assertEqual(self.read_memory(self.child), {"handles": 516, "working_set_bytes": 4096,
                                                           "peak_working_set_bytes": 8192,
                                                           "private_committed_bytes": private})
            private = 0
            with self.assertRaisesRegex(RuntimeError, "private committed"):
                self.read_memory(self.child)

    def paced(self, times):
        self.report["round_seconds"] = 15
        self.memory.side_effect = [{"working_set_bytes": n, "peak_working_set_bytes": 100,
                                    "private_committed_bytes": 200 - n} for n in (82, 64, 55, 83, 68, 51)]
        with patch.object(churn.time, "monotonic", side_effect=times), patch.object(churn.time, "sleep") as pause:
            churn.exercise(self.child, 1234, self.report)
        return [call.args[0] for call in pause.call_args_list]

    def test_pacing_includes_last_round_and_compensates_for_oversleep(self):
        self.assertEqual(self.paced([100, 107, 115.125, 117, 130, 130]), [8, 13])
        self.assertEqual(self.report["trial_elapsed_ms"], 30000)
        self.assertEqual(self.report["windows"][0]["boundary_lag_ms"], 125)
        self.assertEqual(self.report["windows"][1]["boundary_elapsed_ms"], 30000)
        self.assertEqual(self.report["drained_private_quarter_medians_bytes"]["change"], -4)
        self.assertEqual(self.report["boundary_quarter_medians_bytes"]["change"], -4)
        self.assertEqual(self.report["boundary_private_quarter_medians_bytes"]["change"], 4)

    def test_late_wakeup_invalidates_timing_after_clean_stop(self):
        with self.assertRaisesRegex(RuntimeError, "schedule"):
            self.paced([100, 103, 116, 117, 130, 130])
        self.assertFalse(self.report["passed"])
        self.ended.assert_called_once()
        self.close.assert_called_once_with(self.child)

    def test_over_budget_work_cannot_pass_even_inside_wakeup_tolerance(self):
        with self.assertRaisesRegex(RuntimeError, "schedule"):
            self.paced([100, 115.125, 115.125, 117, 130, 130])
        self.assertEqual(self.report["windows"][0]["work_overrun_ms"], 125)
        self.assertFalse(self.report["passed"])

    def long_run(self, slow_drain=False, period=15):
        now = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def sample(child):
            self.assertIs(child, self.child)
            # Growth during the first minute, followed by a flat trace.
            return {"private_committed_bytes": min(now, 75), "working_set_bytes": 32,
                    "peak_working_set_bytes": 64, "handles": 8}

        self.memory.side_effect = sample
        self.report.update(requested_windows=48, round_seconds=period)
        self.connect.side_effect = lambda *args, **kwargs: client()
        if slow_drain:
            first = client()
            first.shutdown.side_effect = lambda *_: sleep(1)
            self.connect.side_effect = [first] + [client() for _ in range(95)]
        with patch.object(churn.time, "monotonic", side_effect=lambda: now), patch.object(churn.time, "sleep", sleep):
            churn.exercise(self.child, 1234, self.report)
        return now

    def matched_run(self, *, arrivals=1, delay=0, slow_setup=0):
        now = 0
        starts, ends = [], []
        self.report.update(arrivals=arrivals, round_seconds=28)
        self.memory.side_effect = [{"working_set_bytes": 4, "peak_working_set_bytes": 5,
                                    "private_committed_bytes": 6}] * 6

        def sleep(seconds):
            nonlocal now
            now += seconds

        def dial(address, timeout):
            if not starts:
                sleep(slow_setup)
            starts.append(now)
            peer = client()

            def finish(direction):
                self.assertEqual(direction, socket.SHUT_WR)
                if not ends:
                    sleep(delay)
                ends.append(now)

            peer.shutdown.side_effect = finish
            return peer

        self.connect.side_effect = dial
        with patch.object(churn.time, "monotonic", side_effect=lambda: now), patch.object(churn.time, "sleep", sleep):
            churn.exercise(self.child, 1234, self.report)
        return starts, ends

    def test_each_lifetime_starts_on_connection_and_excludes_setup(self):
        starts, ends = self.matched_run(slow_setup=0.125)
        self.assertEqual(starts, [0.125, 12, 28, 40])
        self.assertEqual(ends, [13.125, 25, 41, 53])
        self.assertEqual(self.report["trial_elapsed_ms"], 56000)
        self.assertEqual(self.report["windows"][0]["max_connect_lag_ms"], 125)
        for row in self.report["windows"]:
            self.assertEqual(row["lifetime_us"]["p100"], 13_000_000)
            self.assertEqual(row["max_lifetime_error_ms"], 0)
            self.assertEqual(row["idle_ms"], 3000)

    def test_matched_parallel_batches_use_the_same_ramp(self):
        self.replace(churn, "SLOTS", 4)
        starts, ends = self.matched_run(arrivals=2)
        self.assertEqual(starts, [0, 0, 12, 12, 28, 28, 40, 40])
        self.assertEqual(ends, [value + 13 for value in starts])
        self.assertEqual(self.report["replies"], 16)

    def test_out_of_order_connections_close_in_completion_order(self):
        a, b = self.clients[:2]
        order = []
        a.shutdown.side_effect = lambda _: order.append("a")
        b.shutdown.side_effect = lambda _: order.append("b")
        with patch.object(churn, "wait_until") as wait, patch.object(churn.time, "monotonic", side_effect=[13, 14]):
            row = churn.matched_close([a, b], [1, 0])
        self.assertEqual(order, ["b", "a"])
        self.assertEqual([call.args[0] for call in wait.call_args_list], [13, 14])
        self.assertEqual(row["max_lifetime_error_ms"], 0)

    def test_one_late_close_invalidates_a_punctual_round(self):
        with self.assertRaisesRegex(RuntimeError, "connection schedule"):
            self.matched_run(delay=0.5)
        self.assertEqual(self.report["windows"][0]["max_lifetime_error_ms"], 500)
        self.assertEqual(self.report["windows"][0]["idle_ms"], 3000)
        self.assertFalse(self.report["passed"])
        self.close.assert_called_once_with(self.child)

    def test_late_arrival_fails_even_with_exact_lifetime(self):
        with self.assertRaisesRegex(RuntimeError, "connection schedule"):
            self.matched_run(slow_setup=0.5)
        self.assertEqual(self.report["windows"][0]["max_lifetime_error_ms"], 0)
        self.assertFalse(self.report["passed"])

    def test_matched_long_run_keeps_baseline_and_tail_independent_of_period(self):
        self.assertEqual(self.long_run(period=28), 15 + 48 * 28 + 60)
        self.assertEqual(self.report["before_traffic"]["private_committed_bytes"], 15)
        self.assertEqual(self.report["trial_elapsed_ms"], 48 * 28000)
        self.assertEqual([item["seconds"] for item in self.report["idle_tail"]], [15, 30, 45, 60])
        self.assertTrue(all(row["full_overlap_ms"] == 1000 for row in self.report["windows"]))
        self.assertTrue(self.report["passed"])

    def test_long_run_controls_idle_time_and_summarizes_sustained_activity(self):
        self.assertEqual(self.long_run(), 15 + 720 + 60)
        self.assertEqual(self.report["before_traffic"]["private_committed_bytes"], 15)
        self.assertEqual(self.report["trial_elapsed_ms"], 720000)
        self.assertEqual([row["seconds"] for row in self.report["idle_tail"]], [15, 30, 45, 60])
        blocks = self.report["boundary_six_round_medians"]
        self.assertEqual([b["last_round"] for b in blocks], list(range(6, 49, 6)))
        self.assertEqual([b["private_committed_bytes"] for b in blocks], [67.5] + [75] * 7)
        self.assertTrue(all(b["handles"] == 8 for b in blocks))
        self.assertEqual(self.report["connections"], 96)
        for row in self.report["windows"]:
            self.assertEqual(row["hold_ms"], 12000)
            self.assertEqual(row["idle_ms"], 3000)
        self.assertTrue(self.report["passed"])

    def test_slow_drain_invalidates_idle_comparison_despite_ontime_boundary(self):
        with self.assertRaisesRegex(RuntimeError, "idle schedule"):
            self.long_run(slow_drain=True)
        self.assertEqual(self.report["windows"][0]["idle_ms"], 2000)
        self.assertEqual(self.report["windows"][0]["boundary_lag_ms"], 0)
        self.assertFalse(self.report["passed"])
        self.close.assert_called_once_with(self.child)

    def test_no_unpaced_long_run(self):
        with patch.object(churn.sys, "platform", "win32"), patch.object(churn, "ROUNDS", (48,)):
            with self.assertRaisesRegex(ValueError, "48 rounds require"):
                churn.run(None, rounds=48)
        self.connect.assert_not_called()

    def test_arrival_clock_separates_setup_and_echo(self):
        ticks = [0, 1000, 4000, 11000, 12000, 17000, 26000, 27000, 30000, 31000, 36000, 40000]
        with patch.object(churn.time, "perf_counter_ns", side_effect=ticks):
            row = churn.window(self.child, 1234, 1)
        self.assertEqual(row["connect_us"]["p50"], 3)
        self.assertEqual(row["first_echo_us"]["p50"], 7)
        self.assertEqual(row["connect_and_echo_us"]["p100"], 14)
        self.assertEqual(row["full_table_echo_us"]["p100"], 5)

    def test_simultaneous_arrivals_and_memory_trend(self):
        simultaneous = Barrier(2)
        peers = iter(self.clients)

        def connect(address, timeout):
            simultaneous.wait(timeout=2)
            return next(peers)

        self.connect.side_effect = connect
        self.report["arrivals"] = 2
        self.memory.side_effect = [{"working_set_bytes": n, "peak_working_set_bytes": 100, "private_committed_bytes": 50}
                                   for n in (82, 64, 83, 68)]
        churn.exercise(self.child, 1234, self.report)
        self.assertEqual(self.report["replies"], 8)
        self.assertEqual(self.report["drained_quarter_medians_bytes"], {"first": 64, "last": 68, "change": 4})
        for peer in self.clients:
            peer.__exit__.assert_called_once()

    def test_failed_parallel_batch_closes_successful_sibling(self):
        self.report["arrivals"] = 2
        self.connect.side_effect = [TimeoutError, self.clients[0]]
        with self.assertRaises(TimeoutError):
            churn.exercise(self.child, 1234, self.report)
        self.clients[0].__exit__.assert_called_once()
        self.child.kill.assert_called_once()
        self.close.assert_called_once_with(self.child)
        self.assertFalse(self.report["passed"])

    def test_limits_fail_before_build_or_connect(self):
        with patch.object(churn.sys, "platform", "win32"), patch.object(churn._listen, "built") as build:
            for rounds, arrivals in [(999, 1), (2, 0), (2, 512)]:
                with self.assertRaises(ValueError):
                    churn.run(None, rounds, arrivals)
            with self.assertRaisesRegex(ValueError, "round duration"):
                churn.run(None, rounds=2, round_seconds=16)
            build.assert_not_called()
            self.connect.assert_not_called()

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
            churn.run(output, rounds=2)
        self.assertEqual(start.call_args.args[4:], ("2,19,2,2,1234,127.0.0.1,127.0.0.1/32",
                                                   churn._listen.SERVER_VARIABLE))
        partial = json.loads(output.write_text.call_args.args[0])
        self.assertFalse(partial["passed"])
        self.assertEqual(len(partial["windows"]), 1)

    def test_profiled_server_restores_build_flag_and_profile_path(self):
        from crank_lang.backends.c import backend

        def build(typed, folder):
            self.assertTrue(backend.NATIVE_ALLOC_PROFILE)
            return "echo.exe"

        def start(*args):
            self.assertFalse(backend.NATIVE_ALLOC_PROFILE)
            path = Path(os.environ["UNI_ALLOC_PROFILE_OUT"])
            self.assertEqual(path.parent, Path(args[2]))
            path.write_text("uni-alloc-profile 1 4 200 4 0 0 0 180 0", encoding="ascii")
            return self.child

        self.replace(backend, "NATIVE_ALLOC_PROFILE", False)
        self.replace(churn.sys, "platform", "win32")
        self.replace(churn.platform, "platform", Mock(return_value="Windows"))
        listener = MagicMock()
        listener.__enter__.return_value = listener
        listener.getsockname.return_value = ("127.0.0.1", 1234)
        self.replace(churn._listen, "bound_listener", Mock(return_value=listener))
        self.replace(churn._listen, "lowered", Mock(return_value=(None, None)))
        self.replace(churn._listen, "built", build)
        self.replace(churn._listen, "start", start)
        output = Mock()
        with patch.dict(os.environ, {"UNI_ALLOC_PROFILE_OUT": "previous"}):
            churn.run(output, rounds=2, profile_allocations=True)
            self.assertEqual(os.environ["UNI_ALLOC_PROFILE_OUT"], "previous")
        report = json.loads(output.write_text.call_args.args[0])
        self.assertTrue(report["passed"])
        self.assertEqual(report["crank_allocations"]["peak_live_bytes"], 180)

    def test_live_allocations_at_exit_fail_the_instrumented_trial(self):
        profile = Mock()
        profile.read_text.return_value = "uni-alloc-profile 1 4 200 3 0 0 0 180 32"
        with self.assertRaisesRegex(RuntimeError, "remain live"):
            churn.exercise(self.child, 1234, self.report, profile)
        self.assertFalse(self.report["passed"])
        self.assertEqual(self.report["crank_allocations"]["live_bytes_at_exit"], 32)
        self.close.assert_called_once_with(self.child)

    def test_empty_profile_cannot_pass(self):
        profile = Mock()
        profile.read_text.return_value = "uni-alloc-profile 1 0 0 0 0 0 0 0 0"
        with self.assertRaisesRegex(RuntimeError, "empty"):
            churn.exercise(self.child, 1234, self.report, profile)
        self.assertFalse(self.report["passed"])

    def test_manual_windows_only(self):
        workflow = (churn.ROOT / ".github/workflows/server-windows-churn.yml").read_text(encoding="utf-8")
        triggers = workflow.split("\non:\n")[1].split("permissions:")[0].splitlines()
        self.assertEqual([line for line in triggers if not line.startswith("    ")], ["  workflow_dispatch:"])
        self.assertIn("max-parallel: 1", workflow)
        self.assertIn("trial-${{ matrix.trial }}", workflow)
        self.assertIn("--rounds $env:ROUNDS --arrivals $env:ARRIVALS", workflow)
        self.assertIn("--round-seconds $env:ROUND_SECONDS", workflow)
        self.assertIn("options: ['0', '15', '28']", workflow)
        self.assertIn("PROFILE_ALLOCATIONS: ${{ inputs.profile_allocations }}", workflow)
        self.assertIn('--profile-allocations', workflow)
        self.assertIn("options: ['16', '24', '48']", workflow)
        self.assertIn("inputs.round_seconds == '28' && 35", workflow)
        self.assertIn("inputs.rounds == '48' && 20", workflow)
        self.assertIn("runs-on: windows-latest", workflow)
        self.assertIn("python -m tools.bench.server_windows_churn --output windows-churn.json", workflow)
        with patch.object(churn.sys, "platform", "linux"), self.assertRaisesRegex(RuntimeError, "native Windows"):
            churn.run(None)
        self.connect.assert_not_called()

"""HTTP sweep with fake sockets, resource receipts and service progress."""
from contextlib import nullcontext, redirect_stderr
from io import StringIO
import os
import unittest
from unittest.mock import Mock, patch

from tools.bench import server_http_occupancy as sweep


class HttpOccupancy(unittest.TestCase):
    def test_only_manual_hosted_linux_can_start(self):
        env = dict(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
                   CRANK_SERVICE_RUNNER="github-hosted", CRANK_HTTP_OCCUPANCY="true")
        for variable in (*env, "platform"):
            with self.subTest(variable=variable), patch.dict(os.environ, env, clear=True), \
                    patch.object(sweep.sys, "platform", "darwin" if variable == "platform" else "linux"), \
                    patch.object(sweep.capacity, "publish") as publish, redirect_stderr(StringIO()):
                os.environ.pop(variable, None)
                with self.assertRaises(SystemExit):
                    sweep.main(["--output", "unused"])
                publish.assert_not_called()

    def test_preflight_stops_at_first_blocker_and_preserves_eligible_prefix(self):
        for admitted in (0, 1, 3):
            report = {"stages": [{"size": size, "status": "pending"} for size in sweep.SIZES]}
            checks = [None] * admitted + [sweep.capacity.Unavailable("memory")]
            with self.subTest(admitted=admitted), patch.object(sweep.capacity, "host_info"), \
                    patch.object(sweep.capacity, "timeout", return_value=nullcontext()), \
                    patch.object(sweep.limits, "preflight", side_effect=checks), \
                    patch("tests.test_http_service.compile_service") as compile_service, \
                    patch.object(sweep, "sweep") as run:
                sweep.run(report, Mock())
                self.assertEqual(report["status"], "passed" if admitted == 3 else "unavailable")
                self.assertEqual(compile_service.called, bool(admitted))
                if admitted:
                    self.assertEqual(run.call_args.args[1], report["stages"][:admitted])
                else:
                    run.assert_not_called()
                if admitted < 3:
                    self.assertEqual(report["stages"][admitted]["reason"], "memory")

    def test_complete_replies_on_each_peer_including_batch_tail(self):
        stage = {"size": 3}
        peers = [Mock() for _ in range(3)]
        for i, peer in enumerate(peers):
            peer.recv.return_value = sweep.http.oracle.answer(200, sweep.http.value(i))
        with patch.object(sweep, "BATCH", 2):
            sweep.verify(peers, stage, "verified_before", 0)
            self.assertEqual(stage["verified_before"], 3)
            for i, peer in enumerate(peers):
                peer.sendall.assert_called_once_with(sweep.http.GET % i)
            for i, peer in enumerate(peers[:2]):
                peer.recv.return_value = sweep.http.oracle.answer(200, sweep.http.value(i + 1))
            # The last peer returns a stale first-pass response.
            with self.assertRaisesRegex(AssertionError, "verified_after HTTP peer 2"):
                sweep.verify(peers, stage, "verified_after", 1)
            self.assertEqual(stage["verified_after"], 2)

    def test_missing_reader_or_second_rejects_the_stage(self):
        for fault in ("duplicate", "missing", "stalled"):
            def sustained(peers, stage):
                rows = [{"peer": i, "batches_per_second": [1] * 4} for i in range(len(peers))]
                stage["clients"] = rows
                if fault == "duplicate":
                    rows[-1]["peer"] = 0
                elif fault == "missing":
                    rows[-1]["batches_per_second"].pop()
                else:
                    rows[-1]["batches_per_second"][2] = 0

            peers = [Mock() for _ in range(sweep.http.CLIENTS)]
            with self.subTest(fault=fault), patch.object(sweep, "verify") as verify, \
                    patch.object(sweep.http, "sustained", sustained), self.assertRaises(AssertionError):
                sweep.measure(Mock(), 1, peers, [], {"size": len(peers)}, Mock())
            verify.assert_called_once()

    def test_grows_same_cohort_rechecks_limits_and_cleans_up_on_shortage(self):
        for shortage in (False, True):
            peers = [Mock() for _ in range(4)]
            stages = [{"size": n, "limits": {"sources": 2}} for n in (2, 4)]
            report = {}
            receipts = []

            def recheck(stage, count):
                receipts.append(count)
                if shortage and count == 3:
                    raise sweep.capacity.Unavailable("memory")

            def sustained(active, stage):
                self.assertEqual(active, peers[:2])
                stage["clients"] = [{"peer": i, "batches_per_second": [1] * 4} for i in range(2)]

            with self.subTest(shortage=shortage), patch.object(sweep.http, "CLIENTS", 2), \
                    patch.object(sweep.capacity, "descriptors", return_value=nullcontext()), \
                    patch.object(sweep.http, "listener_process", return_value=nullcontext((Mock(), 5))), \
                    patch.object(sweep.limits, "TRANCHE", 1), patch.object(sweep.limits, "recheck", recheck), \
                    patch.object(sweep.scale, "connect", side_effect=peers) as connect, \
                    patch.object(sweep.capacity, "cpu_seconds", return_value=0), \
                    patch.object(sweep.scale, "snapshot", return_value={"descriptors": 8}), \
                    patch.object(sweep.http, "exchange") as exchange, patch.object(sweep.http, "receive"), \
                    patch.object(sweep.http, "sustained", sustained), \
                    patch.object(sweep.http, "stop", side_effect=lambda *a: report.update(idle_closed=3)) as stop, \
                    patch.object(sweep.http, "reopen", side_effect=lambda *a: report.update(reopened_items=3)):
                if shortage:
                    with self.assertRaises(sweep.capacity.Unavailable):
                        sweep.sweep("program", stages, report, Mock())
                    stop.assert_not_called()
                else:
                    sweep.sweep("program", stages, report, Mock())
                    self.assertEqual(stop.call_args.args[1], peers)
                self.assertEqual(receipts, [0, 1, 2, 3])
                self.assertEqual(exchange.call_count, 2)
                self.assertEqual(stages[0]["occupied"], 2)
                self.assertEqual(stages[1]["status"], "unavailable" if shortage else "passed")
                sources = [call.args[1] for call in connect.call_args_list]
                self.assertEqual(sources, (["127.1.0.1", "127.1.0.2"] * 2)[:3 if shortage else 4])
                for i, peer in enumerate(peers):
                    self.assertEqual(peer.close.called, i < len(sources))

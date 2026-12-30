"""Scripted HTTP quota trial checks without opening sockets or building a service."""
from contextlib import nullcontext, redirect_stderr
from io import StringIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.bench import server_http_quota as quota


class QuotaTrial(unittest.TestCase):
    def test_requires_manual_linux_hosted_opt_in(self):
        env = dict(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
                   CRANK_HTTP_QUOTA="true", CRANK_SERVICE_RUNNER="github-hosted")
        for missing in env:
            with patch.dict(os.environ, env, clear=True), patch.object(quota.sys, "platform", "linux"), \
                    patch.object(quota, "build") as build, redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                os.environ.pop(missing)
                quota.main(["--output", "unused"])
            build.assert_not_called()

    def test_compile_identical_source_changing_only_index_switch(self):
        with tempfile.TemporaryDirectory() as root, patch.object(quota._listen, "lowered", return_value=(None, None)), \
                patch("crank_lang.backends.c.backend.CBackend") as emitter, patch.object(quota.subprocess, "run") as run:
            emitter.return_value.generate.return_value = ("service",)
            quota.build(Path(root))
            emitter.return_value.generate.assert_called_once()
            scan, indexed = [call.args[0] for call in run.call_args_list]
            self.assertNotIn("-DUNI_SERVE_INDEXED_QUOTA", scan)
            indexed.remove("-DUNI_SERVE_INDEXED_QUOTA")
            self.assertEqual(scan[:-1], indexed[:-1])

    def test_order_and_costs_and_partial_failure(self):
        report = {"runs": []}

        def measured(program, row):
            offset = 1 if row["arm"] == "indexed" else 0
            row.update(admission={"elapsed_ms": 8 - offset}, server={"rss_bytes": 100 + 2 * offset},
                       tasks={"elapsed_ms": 20 - offset, "servers": [{"cpu_ms": 10 - offset}]})

        with patch.object(quota, "trial", side_effect=measured):
            quota.run(Path("."), report, Mock())
        for summary in report["comparisons"]:
            for arm in quota.ARMS:
                self.assertEqual(summary["median_difference_by_first"][arm],
                                 {"fill_ms": -1, "verified_ms": -1, "rss_bytes": 2, "verified_server_cpu_ms": -1})
        for size in quota.SIZES:
            rows = [r for r in report["runs"] if r["size"] == size]
            self.assertEqual([r["arm"] for r in rows], ["scan", "indexed", "indexed", "scan"] * 2)
            rows[0]["tasks"]["servers"][0] = None
            self.assertNotIn("verified_server_cpu_ms", quota.comparison(size, rows)["median_difference_by_first"]["scan"])
            for row in rows:
                self.assertEqual(row["each"] * quota.SOURCES, size)
                self.assertEqual(row["index_bytes"], size * 24 if row["arm"] == "indexed" else 0)
        report = {"runs": []}
        with patch.object(quota, "trial", side_effect=[None, quota.capacity.Unavailable("resources")]), \
                self.assertRaisesRegex(quota.capacity.Unavailable, "resources"):
            quota.run(Path("."), report, Mock())
        self.assertEqual([r["status"] for r in report["runs"]], ["passed", "unavailable"])

    def test_trial_verifies_before_stop_and_cleans_up_on_incomplete_reply(self):
        for verified in (31, 32):
            row = {"size": 32, "each": 1, "limits": {"ports_per_source": 32}}
            child, peer = Mock(), Mock()

            def populate(child, port, peers, sources, stage, save):
                self.assertEqual(len(set(sources)), quota.SOURCES)
                peers.append(peer)

            with patch.object(quota.limits, "preflight"), patch.object(quota.capacity, "descriptors", return_value=nullcontext()), \
                    patch.object(quota.http, "listener_process", return_value=nullcontext((child, 1))) as listen, \
                    patch.object(quota.costs, "tasks", return_value=nullcontext()), patch.object(quota.scale, "snapshot"), \
                    patch.object(quota.occupancy, "populate", side_effect=populate), \
                    patch.object(quota.occupancy, "verify", side_effect=lambda *args: row.update(verified=verified)), \
                    patch.object(quota.http, "stop", side_effect=lambda *args: row.update(idle_closed=31)) as stop, \
                    patch.object(quota.http, "reopen", side_effect=lambda *args: row.update(reopened_items=13)) as reopen:
                if verified < 32:
                    with self.assertRaisesRegex(AssertionError, "incomplete HTTP quota verification"):
                        quota.trial("service", row)
                    stop.assert_not_called()
                    reopen.assert_not_called()
                else:
                    quota.trial("service", row)
                    self.assertEqual(listen.call_args.kwargs["each"], 1)
                    stop.assert_called_once()
                    reopen.assert_called_once()
            peer.close.assert_called_once()

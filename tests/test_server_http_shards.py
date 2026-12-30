"""Sharded HTTP reader comparison with fake services. Never open a socket."""
from contextlib import contextmanager, nullcontext, redirect_stderr
from io import StringIO
import os
import unittest
from unittest.mock import Mock, patch

from tools.bench import server_http_readers as readers
from tools.bench import server_http_shards as shards


ENV = dict(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
           CRANK_SERVICE_RUNNER="github-hosted", CRANK_HTTP_READERS="true")


def results(count):
    return [({"peer": slot, "replies_per_second": [1] * 4, "verified_replies": 4}, [1000] * 4)
            for slot in readers.slots(count)]


def verified(peers, row, field, offset):
    row[field] = len(peers)


def services(count):
    return [(Mock(pid=-1 - shard), 5000 + shard) for shard in range(count)]


def cohort(readers=64, p99=9):
    return {"readers": readers, "windows": 1, "in_window_replies": 10, "skipped_ticks": 2, "median_window_p99_us": p99,
            "server": {"cpu_ms": 100, "max_observed_rss_bytes": 7}, "driver": {"cpu_ms": 2000}}


class ShardedReaders(unittest.TestCase):
    def window(self, count=4, *, snapshots=None, verify=verified, traffic=None):
        window = {"size": readers.SIZE, "readers": 64}
        share = readers.SIZE // count

        def snapshot(pid):
            size = share if pid < 0 else readers.SIZE
            return {"descriptors": size + 5, "cpu_seconds": 1, "rss_bytes": 100}

        with patch.object(shards.limits, "recheck") as recheck, \
                patch.object(shards.occupancy, "verify", side_effect=verify), \
                patch.object(shards.scale, "snapshot", side_effect=snapshots or snapshot), \
                patch.object(readers, "traffic", new=Mock(return_value=traffic or results(64))), \
                patch.object(shards.asyncio, "run", side_effect=lambda value: value):
            try:
                shards.measure_window(services(count), [None] * readers.SIZE, window, Mock())
            finally:
                recheck.assert_called_once_with(window, readers.SIZE)
        return window

    def test_every_supported_split_keeps_occupancy_and_readers(self):
        for count in shards.COUNTS:
            with self.subTest(shards=count):
                window = self.window(count)
                self.assertEqual(window["verified_before"], readers.SIZE)
                self.assertEqual(window["verified_after"], readers.SIZE)
                self.assertEqual([row["readers"] for row in window["by_shard"]], [64 // count] * count)
                for key in ("verified_replies", "skipped_ticks", "late_replies", "in_window_replies"):
                    self.assertEqual(sum(row[key] for row in window["by_shard"]), window[key])
                self.assertEqual(window["server_after"]["rss_bytes"], 100 * count)
                for active in readers.READERS:
                    groups = [slot // (readers.SIZE // count) for slot in readers.slots(active)]
                    self.assertEqual([groups.count(shard) for shard in range(count)], [active // count] * count)

    def test_uneven_split_rejected(self):
        for count in (3, 8):
            with self.assertRaises(ValueError):
                shards.share_of(readers.SIZE, count)

    def test_one_incomplete_shard_fails(self):
        def verify(peers, row, field, offset):
            verified(peers, row, field, offset)
            row[field] -= row["shard"] == 2

        with self.assertRaisesRegex(AssertionError, "shard 2: incomplete"):
            self.window(verify=verify)

    def test_other_shards_cannot_hide_missing_descriptors(self):
        def snapshot(pid):
            # The sum still exceeds the combined occupancy.
            return {"descriptors": 10 if pid == -2 else 2 * readers.SIZE, "cpu_seconds": 1, "rss_bytes": 1}

        with self.assertRaisesRegex(AssertionError, "shard 1: server descriptor count"):
            self.window(snapshots=snapshot)

    def test_stalled_reader_fails(self):
        data = results(64)
        data[-1][0]["replies_per_second"] = [2, 0, 1, 1]
        with self.assertRaisesRegex(AssertionError, "missing progress"):
            self.window(traffic=data)

    def test_populate_fills_each_service_and_seeds_its_own_items(self):
        filled = []
        clients = shards.http.CLIENTS
        seeds = {shard * 50_000 + key: Mock() for shard in range(2) for key in range(clients)}

        def fill(child, port, peers, sources, stage):
            filled.append(port)
            first = len(peers)
            peers.extend(seeds.get(index) for index in range(first, first + shards.limits.TRANCHE))
            stage["tranches"].append({})

        stage = {"size": readers.SIZE}
        with patch.object(shards.scale, "fill", side_effect=fill), \
                patch.object(shards.http, "exchange") as exchange:
            shards.populate(services(2), [], [], stage, Mock())
        self.assertEqual(filled, [5000, 5000, 5001, 5001])
        self.assertEqual([row["shard"] for row in stage["tranches"]], [0, 0, 1, 1])
        self.assertEqual([call.args[0] for call in exchange.call_args_list], list(seeds.values()))
        for peer in seeds.values():
            peer.setsockopt.assert_called_once()

    def test_sweep_divides_ceilings_and_checks_every_restart(self):
        started, restricted = [], []

        @contextmanager
        def listener(program, folder, count, peer_range):
            started.append((folder, count, peer_range))
            yield Mock(pid=-len(started)), 5000 + len(started)

        def restrict(child, ceiling):
            restricted.append(ceiling)
            return ceiling

        def measure(services, peers, sources, stage, save):
            for row in stage["by_shard"]:
                row["idle_closed"] = row["size"] - 1

        for lost in (None, 3):
            started.clear()
            restricted.clear()
            stage = {"size": readers.SIZE, "shards": 4, "limits": {"sources": 2}}

            def reopen(program, folder, row):
                self.assertEqual(folder.name, str(row["shard"]))
                row["reopened_items"] = shards.http.CLIENTS + (row["shard"] != lost)

            with self.subTest(lost=lost), patch.object(shards.capacity, "descriptors", return_value=nullcontext()), \
                    patch.object(shards.os, "sched_getaffinity", return_value={0, 1}, create=True), \
                    patch.object(shards.http, "listener_process", side_effect=listener), \
                    patch.object(shards, "restrict", side_effect=restrict), \
                    patch.object(shards, "measure", side_effect=measure), \
                    patch.object(shards.http, "reopen", side_effect=reopen):
                if lost is None:
                    shards.sweep("program", stage, Mock())
                    self.assertEqual(stage["status"], "passed")
                else:
                    with self.assertRaisesRegex(AssertionError, "shard 3: incomplete HTTP shutdown"):
                        shards.sweep("program", stage, Mock())
                    self.assertEqual(stage["status"], "failed")
                self.assertEqual(len({folder for folder, _, _ in started}), 4)
                self.assertEqual(sum(count for _, count, _ in started), readers.SIZE)
                self.assertEqual({peers for _, _, peers in started}, {"127.1.0.0/16"})
                self.assertEqual(sum(restricted), readers.SIZE + 200)

    def test_comparison_requires_equal_load(self):
        single = {"cohorts": [cohort()]}
        other = {"shards": 2, "available_cpus": 4, "cohorts": [cohort(p99=5)]}
        report = shards.compare(single, other)
        self.assertEqual(report["cohorts"][0]["single"]["median_window_p99_us"], 9)
        self.assertEqual(report["cohorts"][0]["sharded"]["median_window_p99_us"], 5)
        self.assertEqual(report["cohorts"][0]["single"]["driver_core_share"], 0.5)
        other["cohorts"] = [cohort(readers=256)]
        with self.assertRaisesRegex(AssertionError, "different reader loads"):
            shards.compare(single, other)
        other["cohorts"] = []
        with self.assertRaises(ValueError):
            shards.compare(single, other)

    def test_opt_in_adds_only_the_requested_comparison(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(readers.sys, "platform", "linux"), \
                patch.object(readers.capacity, "publish"), redirect_stderr(StringIO()), \
                patch.object(readers, "run") as run:
            for args, expected in (([], [None]), (["--shards", "2"], [None, 2]), (["--shards", "4"], [None, 4])):
                readers.main(["--output", "unused", *args])
                self.assertEqual([stage.get("shards") for stage in run.call_args.args[0]["stages"]], expected)
            for args in (["--shards", "3"], ["--shards", "2", "--windows", "8"]):
                with self.assertRaises(SystemExit):
                    readers.main(["--output", "unused", *args])
            self.assertEqual(run.call_count, 3)

    def test_failed_baseline_skips_shards(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(readers.sys, "platform", "linux"), \
                patch.object(readers.capacity, "publish") as publish, redirect_stderr(StringIO()), \
                patch.object(readers, "run", side_effect=AssertionError("baseline")):
            self.assertEqual(readers.main(["--output", "unused", "--shards", "2"]), 1)
        self.assertEqual(publish.call_args.args[1]["stages"][1]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()

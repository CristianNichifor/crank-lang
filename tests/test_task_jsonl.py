"""Small interpreter checks and synthetic clocks for the manual JSONL experiment."""
import io
import json
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from tools.bench import task_jsonl as trial
from program_runs import Interpreted


class JsonlPartitionTests(unittest.TestCase):
    def test_same_objects_different_layouts(self):
        prefix, spread = trial.records("prefix", 128), trial.records("spread", 128)
        uniform = trial.records("uniform", 128)
        self.assertEqual(sum(map(len, uniform)), sum(map(len, prefix)))
        self.assertEqual(max(map(len, uniform)) - min(map(len, uniform)), 1)
        self.assertCountEqual(prefix, spread)
        self.assertEqual(trial.reference(prefix)[0], trial.reference(spread)[0])
        self.assertNotEqual(trial.reference(prefix)[1], trial.reference(spread)[1])
        self.assertEqual([i for i, line in enumerate(spread) if len(line) > 1024], [0, 64])
        self.assertEqual([i for i, line in enumerate(prefix) if len(line) > 1024], [0, 1])
        for layout in (prefix, spread):
            parts = trial.partition_sizes(layout, "bytes")
            self.assertLessEqual(len(parts), 16)
            self.assertEqual(sum(parts), sum(map(len, layout)))
            self.assertGreater(min(parts), 0)
            self.assertEqual(parts[0], len(layout[0]))  # indivisible long line
            self.assertLess(max(parts), max(trial.partition_sizes(layout, "cap-128")))

    def test_caps_split_equal_bytes_into_different_claim_counts(self):
        lines = [b"x\n"] * 8193
        for policy, grain in (("cap-64", 64), ("cap-128", 128), ("cap-256", 256)):
            self.assertEqual(trial.partition_sizes(lines, policy), [2 * grain] * (8192 // grain) + [2])
        self.assertEqual(trial.partition_sizes(lines, "indexed"), trial.partition_sizes(lines, "adaptive"))
        self.assertEqual(trial.partition_sizes(lines, "adaptive")[0], 1026)

    def test_all_paths_process_every_line_once_and_cancel_at_a_whole_claim(self):
        program = Interpreted(trial.SOURCE, 1_000_000)
        lines = [json.dumps({"message": "x" * size, "id": i + 1}).encode() + b"\n"
                 for i, size in enumerate([512, 3, 5, 1, 200, 1, 3, 4, 5, 6, 8, 10, 4, 12, 4, 5, 6])]
        checksum = sum((i + 1) * (len(line) - 1) for i, line in enumerate(lines))
        for policy, selector in trial.POLICIES.items():
            with self.subTest(policy=policy):
                status, output, error = program.run([selector], b"".join(lines))
                self.assertEqual(status, 0, error)
                total, ordered, rows, claims, prep, run = map(int, output.split())
                self.assertEqual(total, checksum)
                self.assertEqual((total, ordered, rows), trial.reference(lines))
                parts = trial.partition_sizes(lines, policy)
                self.assertEqual(claims, len(parts))
                self.assertGreaterEqual(min(prep, run), 0)
                if policy != "serial":
                    status, output, error = program.run([selector + "!"], b"".join(lines))
                    self.assertEqual(status, 0, error)
                    prefix = b"".join(lines)[:parts[0]].splitlines(keepends=True)
                    self.assertEqual(tuple(map(int, output.split()[:4])), (*trial.reference(prefix), 1))

    def test_paired_speedup_includes_cost_of_preparing_claims(self):
        lines = [b'{"id":2}\n'] * 16
        order, probes = [], []

        def fake(binary, policy, source, deadline, expected, *, cancel=False):
            if cancel:
                probes.append(policy)
                self.assertEqual(expected, (16, 16, 1, 1))
                return None
            order.append(policy)
            self.assertEqual(expected, (256, 2176, 16, 1 if policy == "serial" else 16))
            prep, run = (0, 100) if policy == "serial" else (80, 45)
            if policy == "indexed": run = 70
            if policy == "cap-128": run = 20
            return dict(prepare_ns=prep, run_ns=run, total_ns=prep + run, wall_ns=200)

        with patch.object(trial, "sample", side_effect=fake):
            data = trial.trial("mock", lines, None, 1)
        self.assertCountEqual(probes, set(trial.POLICIES) - {"serial"})
        self.assertEqual(len(order), 301)
        for policy in trial.POLICIES:
            self.assertEqual(order[7::7].count(policy), 6)
        row = data["policies"]["bytes"]
        self.assertEqual(row["paired_speedup"], {"wall_ns": 1.0, "total_ns": 0.8})
        self.assertEqual(row["p95_total_ns"], 125)
        self.assertEqual(row["vs_indexed"]["total_ns"], 1.2)
        self.assertEqual(row["vs_cap_128"]["total_ns"], 0.8)
        self.assertEqual(row["vs_adaptive"]["total_ns"], 1)
        self.assertEqual(row["faster_than_adaptive"], 0)
        self.assertEqual(row["participants"], 4)
        self.assertEqual(data["policies"]["indexed"]["participants"], 1)
        self.assertEqual(data["policies"]["cap-128"]["faster_than_adaptive"], 42)
        self.assertEqual(row["cancelled_after_rows"], 1)
        self.assertEqual(len(row["samples"]), 42)
        text = trial.summary({"runner": {"architecture": "test", "available_cpus": 4}, "layouts": {"prefix": data}})
        self.assertIn("0.80× | 1.00×", text)

    def test_cancelled_sample_checks_prefix_and_allows_idle_worker_clock(self):
        with patch.object(trial.subprocess, "run", return_value=SimpleNamespace(stdout=b"18 18 1 1 8 0")) as run:
            trial.sample("mock", "cap-64", io.BytesIO(), float("inf"), (18, 18, 1, 1), cancel=True)
            self.assertEqual(run.call_args.args[0], ["mock", "l!"])
            with self.assertRaises(ValueError):
                trial.sample("mock", "cap-64", io.BytesIO(), float("inf"), (18, 18, 2, 1), cancel=True)

    def test_refuses_bad_checksum_claim_count_and_timings(self):
        for output in (b"99 72 2 1 4 8", b"42 71 2 1 4 8", b"42 72 1 1 4 8",
                       b"42 72 2 2 4 8", b"42 72 2 1 -1 8", b"42 72 2 1 3 0"):
            with self.subTest(output=output), patch.object(trial.subprocess, "run", return_value=SimpleNamespace(stdout=output)):
                with self.assertRaises(ValueError):
                    trial.sample("mock", "bytes", io.BytesIO(), float("inf"), (42, 72, 2, 1))

    def test_manual_only_and_deadline(self):
        with patch.object(trial.tasks, "hosted", return_value=False), redirect_stderr(io.StringIO()), \
                patch.object(trial, "collect") as collect, self.assertRaises(SystemExit):
            trial.main(["--output", "ignored", "--summary", "ignored"])
        collect.assert_not_called()
        with self.assertRaises(TimeoutError):
            trial.sample("mock", "bytes", io.BytesIO(), 0, (42, 72, 2, 1))

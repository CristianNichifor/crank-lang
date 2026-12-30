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
        prefix, spread = trial.records(False, 128), trial.records(True, 128)
        self.assertCountEqual(prefix, spread)
        self.assertEqual([i for i, line in enumerate(spread) if len(line) > 1024], [0, 64])
        self.assertEqual([i for i, line in enumerate(prefix) if len(line) > 1024], [0, 1])
        for layout in (prefix, spread):
            parts = trial.partition_sizes(layout, "bytes")
            self.assertLessEqual(len(parts), 16)
            self.assertEqual(sum(parts), sum(map(len, layout)))
            self.assertGreater(min(parts), 0)
            self.assertEqual(parts[0], len(layout[0]))  # indivisible long line
            self.assertLess(max(parts), max(trial.partition_sizes(layout, "cap-128")))

    def test_four_paths_process_every_line_once(self):
        program = Interpreted(trial.SOURCE, 1_000_000)
        lines = [json.dumps({"message": "x" * size, "id": i + 1}).encode() + b"\n"
                 for i, size in enumerate([512, 3, 5, 1, 200, 1, 3, 4, 5, 6, 8, 10, 4, 12, 4, 5, 6])]
        checksum = sum((i + 1) * (len(line) - 1) for i, line in enumerate(lines))
        for policy, selector in trial.POLICIES.items():
            with self.subTest(policy=policy):
                status, output, error = program.run([selector], b"".join(lines))
                self.assertEqual(status, 0, error)
                total, claims, prep, run = map(int, output.split())
                self.assertEqual(total, checksum)
                self.assertEqual(claims, len(trial.partition_sizes(lines, policy)))
                self.assertGreaterEqual(min(prep, run), 0)

    def test_paired_speedup_includes_cost_of_preparing_claims(self):
        lines = [b'{"id":2}\n']
        order = []

        def fake(binary, policy, source, deadline, checksum, claims):
            order.append(policy)
            self.assertEqual((checksum, claims), (16, 1))
            prep, run = (0, 100) if policy == "serial" else (80, 45)
            return dict(prepare_ns=prep, run_ns=run, total_ns=prep + run, wall_ns=200)

        with patch.object(trial, "sample", side_effect=fake):
            data = trial.trial("mock", lines, None, 1)
        self.assertEqual(len(order), 164)
        self.assertEqual(order[4::4].count("bytes"), 10)
        row = data["policies"]["bytes"]
        self.assertEqual(row["paired_speedup"], {"wall_ns": 1.0, "total_ns": 0.8})
        self.assertEqual(row["p95_total_ns"], 125)
        self.assertEqual(len(row["samples"]), 40)
        text = trial.summary({"runner": {"architecture": "test", "available_cpus": 4}, "layouts": {"prefix": data}})
        self.assertIn("0.80× | 1.00×", text)

    def test_refuses_bad_checksum_claim_count_and_timings(self):
        for output in (b"99 1 4 8", b"42 2 4 8", b"42 1 -1 8", b"42 1 3 0"):
            with self.subTest(output=output), patch.object(trial.subprocess, "run", return_value=SimpleNamespace(stdout=output)):
                with self.assertRaises(ValueError):
                    trial.sample("mock", "bytes", io.BytesIO(), float("inf"), 42, 1)

    def test_manual_only_and_deadline(self):
        with patch.object(trial.tasks, "hosted", return_value=False), redirect_stderr(io.StringIO()), \
                patch.object(trial, "collect") as collect, self.assertRaises(SystemExit):
            trial.main(["--output", "ignored", "--summary", "ignored"])
        collect.assert_not_called()
        with self.assertRaises(TimeoutError):
            trial.sample("mock", "bytes", io.BytesIO(), 0, 42, 1)

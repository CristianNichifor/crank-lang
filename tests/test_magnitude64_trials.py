"""Hosted-only native probe. Exercise comparison policy without building a binary."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.bench import magnitude64 as trial


class MagnitudeTrials(unittest.TestCase):
    def test_prefix_oracle(self):
        for ty in ("i64", "u64"):
            errors = {case for case, seed, values in trial.vectors(ty)
                      if trial.oracle(ty, seed, values) is None}
            self.assertEqual(errors, {"late-overflow"} | (
                {"prefix-overflow", "prefix-underflow"} if ty == "i64" else {"maximum-spill"}))

    def test_output_and_exact_site(self):
        with patch.object(subprocess, "run") as process:
            process.return_value = subprocess.CompletedProcess([], 0, b"8 400\n", b"")
            self.assertEqual(trial.run("exe", bytes(8), 1, 8, "i64"), 400)
            with self.assertRaisesRegex(ValueError, "expected 9"):
                trial.run("exe", bytes(8), 1, 9, "i64")
            diag = b"sum.crk:3:15: error[R002]: Integer overflow for i64\n"
            process.return_value = subprocess.CompletedProcess([], -4, b"", diag)
            self.assertEqual(trial.run("exe", bytes(8), 1, None, "i64"), (-4, diag.decode()))
            with self.assertRaisesRegex(ValueError, "unexpected overflow"):
                trial.run("exe", bytes(8), 1, None, "u64")
        with patch.object(trial, "vectors", return_value=[("spill", 2**64 - 1, [1])]), \
                patch.object(trial, "run", side_effect=[(-4, "site A"), (-4, "site B")]):
            with self.assertRaisesRegex(ValueError, "different trap"):
                trial.verify(dict.fromkeys(trial.ARMS), "u64")

    def test_pairing_and_evidence(self):
        def fake_build(root, ty, arm):
            return root / arm / "reduce", {"text_bytes": 100}

        def fake_run(exe, data, rounds, expected, ty, wrapper=()):
            if expected is None:
                return -4, "overflow"
            return 100 if exe.parent.name == "checked" else 50

        with TemporaryDirectory() as temp, patch.object(trial.timing, "runner", return_value={}), \
                patch.object(trial, "build", fake_build), patch.object(trial, "run", side_effect=fake_run) as runs, \
                patch.object(trial, "parse_cachegrind", return_value={"instructions": 999}):
            trial.main(Path(temp))
            results = json.loads((Path(temp) / "magnitude64.json").read_text())["results"]
            for ty in ("i64", "u64"):
                for row in results[ty]["cases"].values():
                    self.assertEqual(row["paired_speedup"], 2)
                    self.assertEqual(row["process_Ir"], dict.fromkeys(trial.ARMS, 999))
                    self.assertEqual(len(row["elapsed_ns"]["checked"]["samples"]), 8)
            for a, b in zip(runs.call_args_list[::2], runs.call_args_list[1::2], strict=True):
                self.assertEqual(a.args[1:5], b.args[1:5])
                self.assertNotEqual(a.args[0], b.args[0])

"""The frozen edit-reuse workload and its measurement script."""
import json
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.native_build import host_target
from tools.bench import benchmark_edit_reuse as harness

EXPECTED = "edit-reuse workload 669258675"


def uni(*arguments, timeout=300):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)],
                          cwd=ROOT, capture_output=True, text=True, timeout=timeout)


class EditReuseWorkloadTests(unittest.TestCase):
    def test_windows_relative_paths_preserve_workload_pin(self):
        relative_to = Path.relative_to

        def windows_relative_to(path, root):
            return PureWindowsPath(relative_to(path, root))

        with patch.object(Path, "relative_to", windows_relative_to):
            self.assertEqual(harness.workload_sha256(), harness.WORKLOAD_SHA256)

    def test_pin_detects_crlf_in_a_nested_source(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = harness.prepare(Path(directory) / "workload")
            source = entry.parent / "graph" / "parser.crk"
            original = source.read_bytes()
            self.assertIn(b"\n", original)
            self.assertNotIn(b"\r", original)
            source.write_bytes(original.replace(b"\n", b"\r\n"))
            self.assertNotEqual(harness.workload_sha256(entry.parent), harness.WORKLOAD_SHA256)

    def test_workload_is_pinned_and_every_scripted_edit_applies(self):
        self.assertEqual(harness.workload_sha256(), harness.WORKLOAD_SHA256)
        self.assertEqual(set(harness.EDITS), set(harness.SCENARIOS)
                         - {"cold", "unchanged", "unchanged-after-edit"})
        with tempfile.TemporaryDirectory() as directory:
            entry = harness.prepare(Path(directory) / "workload")
            seen = [harness.inventory(entry.parent)]
            for scenario in harness.SCENARIOS:
                harness.mutate(entry.parent, scenario)
                current = harness.inventory(entry.parent)
                self.assertEqual(current != seen[-1], scenario in harness.EDITS, scenario)
                seen.append(current)
            with self.assertRaisesRegex(ValueError, "edit anchor"):
                harness.mutate(entry.parent, "leaf-body")
            edited = uni("run", entry)
            self.assertEqual(edited.returncode, 0, edited.stdout + edited.stderr)
            self.assertIn("edit-reuse workload ", edited.stdout)
            self.assertNotIn(EXPECTED, edited.stdout)
        self.assertEqual(harness.workload_sha256(), harness.WORKLOAD_SHA256)

    def test_workload_agrees_between_the_interpreter_and_native_code(self):
        interpreted = uni("run", harness.WORKLOAD / "main.crk")
        self.assertEqual(interpreted.returncode, 0, interpreted.stdout + interpreted.stderr)
        self.assertEqual(interpreted.stdout.splitlines()[0], EXPECTED)
        if shutil.which("clang") is None and shutil.which("cc") is None:
            self.skipTest("no C compiler")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "workload"
            built = uni("build", harness.WORKLOAD / "main.crk", "--target", "native",
                        "--native-artifact", "exe", "-o", output)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            executable = output / host_target().program_name
            self.assertTrue(executable.is_file(), executable)
            native = subprocess.run([str(executable)], capture_output=True, text=True, timeout=60)
            self.assertEqual(native.returncode, 0, native.stdout + native.stderr)
            self.assertEqual(native.stdout.splitlines()[0], EXPECTED)

    def test_measurement_reports_each_request_kind_against_fresh_compiles(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            report = harness.run(output, rounds=1)
            markdown = (output / "report.md").read_text()
            self.assertTrue(markdown.startswith("# Edit-reuse measurement"))
            self.assertIn("## Arm `module`", markdown)
            self.assertIn("Modules checked / reused", markdown)
            measured = {
                arm: json.loads((output / f"{arm}-measure-0" / "result.json").read_text())["samples"]
                for arm in harness.MEASUREMENT_ARMS
            }
        self.assertEqual(report["workload_sha256"], harness.WORKLOAD_SHA256)
        self.assertEqual(tuple(report["summary"]), ("session", "session+bundle", "module"))
        for arm, samples in measured.items():
            for sample, reference in zip(samples, measured["session"]):
                with self.subTest(arm=arm, scenario=sample["scenario"]):
                    self.assertEqual(sample["scenario"], reference["scenario"])
                    self.assertEqual(sample["sources"], reference["sources"])
                    self.assertNotIn("phases", sample)
                    row = report["summary"][arm][sample["scenario"]]
                    self.assertEqual(row["fresh_ns"], [sample["fresh_ns"]])
                    self.assertEqual(row["session_ns"], [sample["session_ns"]])
                    self.assertIn("unattributed", row["phases"])
        modules = report["summary"]["module"]
        self.assertEqual(tuple(modules), harness.SCENARIOS)
        for scenario, row in modules.items():
            stats, = row["module_stats_by_round"]
            self.assertEqual(stats, row["module_stats"], scenario)
            self.assertGreaterEqual(stats["checked"], 0, scenario)
            self.assertGreaterEqual(stats["reused"], 0, scenario)
        self.assertEqual(modules["cold"]["module_stats"]["reused"], 0)
        self.assertTrue(any(row["module_stats"]["reused"] > 0
                            and row["module_stats"]["fallback"] is None
                            for row in modules.values()))

        unchanged = {"unchanged", "unchanged-after-edit"}
        for arm in harness.ARMS:
            scenarios = report["summary"][arm]
            self.assertEqual(tuple(scenarios), harness.SCENARIOS)
            for scenario, row in scenarios.items():
                reused = arm == "session+bundle" and scenario in unchanged
                queries = row["dependency_queries"]
                if reused:
                    self.assertIsNone(queries)
                else:
                    self.assertEqual(queries["functions"], row["functions"])
                    self.assertEqual(queries["demanded"],
                                     queries["unchanged"] + queries["changed"])
                    self.assertLessEqual(queries["dirty"], queries["demanded"])
                    if scenario == "cold":
                        self.assertEqual(queries["unchanged"], 0)
                    elif scenario in unchanged:
                        self.assertGreater(queries["summaries_reused"], 0)
                self.assertEqual(row["bundle_reused"], reused, (arm, scenario))
                self.assertEqual("resolution" in row["phases"], not reused, (arm, scenario))
                self.assertEqual(row["counters"].get("session_bundle_hits", 0), int(reused))
                self.assertIn("unattributed", row["phases"], scenario)
                self.assertEqual(sum(row["eligibility"].values()), row["functions"])
            # The workload loads a function with an Allocator (io.Error brings
            # io.read_stream) but never calls it, so it gets the plain runtime
            # and its scalar bodies are reused: a scalar edit emits one body.
            bodies = scenarios["cold"]["c_bodies_emitted"]
            self.assertGreater(bodies, 1)
            self.assertEqual(scenarios["cold"]["c_bodies_reused"], 0)
            self.assertEqual(scenarios["scalar-leaf-body"]["c_bodies_emitted"], 1)
            self.assertEqual(scenarios["scalar-leaf-body"]["c_bodies_reused"], bodies - 1)
            self.assertEqual(scenarios["leaf-body"]["c_bodies_emitted"], 0)
            self.assertEqual(scenarios["leaf-body"]["c_bodies_reused"], bodies)
            self.assertEqual(scenarios["unchanged"]["c_bodies_reused"],
                             scenarios["cold"]["c_bodies_emitted"])
            # A reused bundle stages nothing. Otherwise a body edit rechecks the
            # edited function and the specializations, while interface, layout
            # and generic edits recheck every aggregate function. Both arms
            # must carry: the published entries hold the carried keys.
            functions = scenarios["cold"]["functions"]
            entries = scenarios["cold"]["function_entries"]
            for scenario, row in scenarios.items():
                staged = 0 if row["bundle_reused"] else functions
                self.assertEqual(row["rechecks_run"] + row["rechecks_skipped"], staged,
                                 (arm, scenario))
            self.assertEqual(scenarios["cold"]["rechecks_skipped"], 0)
            specializations = report["summary"]["session"]["unchanged"]["rechecks_run"]
            self.assertLess(specializations, functions // 2)
            for scenario in ("scalar-leaf-body", "leaf-body"):
                self.assertEqual(scenarios[scenario]["rechecks_run"], specializations + 1,
                                 (arm, scenario))
            for scenario in ("interface", "layout", "generic-body"):
                # report.crk is imported by main.crk only: every other module carries.
                self.assertGreater(scenarios[scenario]["rechecks_skipped"], entries,
                                   (arm, scenario))
                self.assertGreater(scenarios[scenario]["rechecks_run"], specializations + 1,
                                   (arm, scenario))
            eligibility = scenarios["unchanged"]["eligibility"]
            self.assertEqual(eligibility["reusable"], scenarios["unchanged"]["function_entries"])
            self.assertGreater(eligibility["non-scalar return"], eligibility["reusable"])


if __name__ == "__main__":
    unittest.main()

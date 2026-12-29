"""Schedule and subprocess boundaries for the optional scalar C export replay."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import edit_stress as stress


class ScalarExportStressTests(unittest.TestCase):
    def test_all_entry_rewrites_keep_one_export_without_editing_dependencies(self):
        plan = stress.plan(1, 80)
        exported = stress.with_scalar_export(plan)
        self.assertIs(stress.with_scalar_export(exported), exported)
        self.assertNotIn("scalar_exports", plan)
        self.assertTrue(exported["steps"][0]["require_module"])
        rewrites = 0
        for before, after in zip(plan["steps"], exported["steps"], strict=True):
            original, changed = before["files"].copy(), after["files"].copy()
            if "main.crk" in original:
                rewrites += 1
                entry = changed.pop("main.crk")
                self.assertEqual(entry.count('export extern "C" fn stress_scalar_adjust'), 1)
                self.assertTrue(entry.startswith(original.pop("main.crk")))
            self.assertEqual(original, changed)
        self.assertGreater(rewrites, 1)
        self.assertEqual(plan, stress.plan(1, 80))

    def test_config_reports_and_replay_select_only_module_workers(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            launched = []

            def process(command, **options):
                if command[0] == "git":
                    return SimpleNamespace(stdout="")
                config = json.loads(Path(command[-1]).read_text())
                launched.append(config)
                arm = config["arm"]
                row = dict(outcome="ok", bundle="same", bundle_reused=False, resident_kib=None, latency_ns=1)
                if arm in (stress.MODULE, stress.MODULE_COMPILE):
                    row["module"] = dict(checked=1, reused=0, fallback=None)
                if arm == stress.MODULE_COMPILE:
                    row.update(ir_verified=True, body_hits=0, eligible_bodies_emitted=1)
                Path(config["result"]).write_text(json.dumps(dict(records=[row], peak_kib=1)))

            def run(name, *options, enabled):
                launched.clear()
                output = root / name
                args = ["--output-dir", str(output), "--steps", "1", "--cold", "1",
                        "--verify-module-compile", *options]
                with patch.object(stress.subprocess, "run", side_effect=process), redirect_stdout(io.StringIO()):
                    self.assertEqual(stress.main(args), 0)
                report = json.loads((output / "report.json").read_text())
                self.assertIs(report["scalar_exports"], enabled)
                word = "enabled" if enabled else "disabled"
                self.assertIn(f"exports are {word}", (output / "report.md").read_text())
                self.assertEqual(len(launched), 6)  # Four timed workers, one cold and one inspectable.
                self.assertEqual({row["arm"] for row in launched if row["scalar_exports"]},
                                 {stress.MODULE, stress.MODULE_COMPILE} if enabled else set())
                schedule = json.loads((output / "schedule.json").read_text())
                for config in launched:
                    self.assertEqual(config["steps"], schedule["steps"])
                    self.assertEqual(config["steps"][0]["files"]["main.crk"].count('export extern "C"'), int(enabled))
                return report

            ordinary = run("ordinary", enabled=False)
            selected = run("selected", "--scalar-exports", enabled=True)
            replayed = run("replayed", "--replay", str(root / "selected" / "schedule.json"), enabled=True)
            for key in ("workload_sha256", "schedule_sha256"):
                self.assertNotEqual(ordinary[key], selected[key])
                self.assertEqual(replayed[key], selected[key])

    def test_cold_fallback_does_not_count_as_export_support(self):
        schedule = stress.with_scalar_export(stress.diamond_plan())
        expected = {"outcome": "ok", "bundle": "same"}
        actual = {**expected, "module": {"fallback": "C interface"}}
        failures = stress.check_session(stress.MODULE, schedule["steps"][:1], [expected], [actual])
        self.assertEqual([row["check"] for row in failures], ["module-required"])

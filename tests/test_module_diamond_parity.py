"""A shared record changes below two callers with an unchanged scalar API."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import edit_stress as stress


class DiamondScheduleTests(unittest.TestCase):
    def test_schedule_exercises_same_stamp_edits_and_reverses_the_exact_tree(self):
        plan = stress.diamond_plan()
        self.assertEqual(plan, json.loads(json.dumps(plan)))
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            leaf = folder / "model.crk"
            for step in plan["steps"]:
                if step["write"] == "keep-times":
                    before = leaf.stat()
                    text = leaf.read_bytes()
                stress.write_step(folder, step)
                if step["write"] == "keep-times":
                    after = leaf.stat()
                    self.assertEqual((before.st_mtime_ns, before.st_size), (after.st_mtime_ns, after.st_size))
                    self.assertNotEqual(text, leaf.read_bytes())
            self.assertEqual({path.name: path.read_text() for path in folder.iterdir()}, plan["steps"][0]["files"])

    def test_reference_detects_false_changes_and_stale_layouts(self):
        steps = stress.diamond_plan()["steps"]
        bundles = ["initial", "initial", "private", None, None, "narrow", "wide", None, "wide", "narrow", "initial"]
        records = [{"outcome": "ok", "bundle": bundle} if bundle else
                   {"outcome": "fault", "diagnostic": {"code": step["code"]}}
                   for step, bundle in zip(steps, bundles, strict=True)]
        self.assertEqual(stress.check_reference(steps, records), [])
        records[6]["bundle"] = "narrow"
        records[-1]["bundle"] = "changed"
        failures = stress.check_reference(steps, records)
        self.assertEqual([(row["step"], row["check"]) for row in failures],
                         [(6, "bundle-transition"), (8, "bundle-transition"), (10, "bundle-transition")])

    def test_matching_outputs_do_not_hide_fallback_or_a_cold_restart(self):
        steps = stress.diamond_plan()["steps"][:2]
        reference = [{"outcome": "ok", "bundle": "same"} for _ in steps]
        records = deepcopy(reference)
        records[0]["module"] = {"fallback": "unsupported"}
        records[1]["module"] = {"fallback": None, "reused": 0}
        failures = stress.check_session(stress.MODULE, steps, reference, records)
        self.assertEqual([(row["step"], row["check"]) for row in failures],
                         [(0, "module-required"), (1, "module-reuse")])

    def test_cli_selects_diamond_schedule(self):
        with patch.object(stress, "run", return_value={"failures": []}) as run, patch.object(stress, "describe"):
            with patch("builtins.print"):
                self.assertEqual(stress.main(["--output-dir", "unused", "--diamond"]), 0)
            self.assertTrue(run.call_args.kwargs["diamond"])


class DiamondWorkerTests(unittest.TestCase):
    def test_shared_record_migration_repair_and_reversal(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            report = stress.run(output, diamond=True, cold=0)
            self.assertEqual(report["failures"], [])
            self.assertEqual(report["workload"], "diamond")
            self.assertNotEqual(report["workload_sha256"], stress.reuse.WORKLOAD_SHA256)
            self.assertEqual(report["codes"], ["E107", "E202"])
            self.assertEqual(report["module_compile_verification"]["verified_ir"], 8)
            self.assertEqual(report["module_compile_verification"]["fallback_bundles"], 0)
            self.assertEqual(report["not_covered"], [])
            for worker in ("module-0", "module-compile"):
                records = json.loads((output / "workers" / f"{worker}.result.json").read_text())["records"]
                self.assertEqual(Path(records[4]["diagnostic"]["file"]).name, "south.crk")
                for index in (3, 4, 7):
                    self.assertTrue(records[index]["published_kept"])
                if worker == "module-compile":
                    self.assertIn("fixed.crk", {Path(path).name for path in records[0]["rechecked"]})
                    for row in records[1:]:
                        if row["outcome"] == "ok":
                            self.assertNotIn("fixed.crk", {Path(path).name for path in row["rechecked"]})
                self.assertEqual(records[0]["bundle"], records[-1]["bundle"])
                self.assertEqual(records[6]["bundle"], records[8]["bundle"])
                self.assertNotEqual(records[5]["bundle"], records[6]["bundle"])


if __name__ == "__main__":
    unittest.main()

"""The differential edit stress harness, tools/bench/edit_stress.py."""
import copy
import gzip
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault
from tools.bench import edit_stress as stress
from tools.bench.benchmark_semantic_session import compile_fresh_stable

MAIN = """fn twice(value: u64) -> u64 { return value * 2 }
fn main() -> void { print(twice(21)) }
"""


def step(kind, text, expect="ok", code=None, write="in-place"):
    return {"kind": kind, "name": kind, "expect": expect, "code": code, "write": write,
            "files": {} if text is None else {"main.crk": text}}


def small_schedule():
    """The request kinds of a full run on a program that compiles quickly."""
    private = MAIN.replace("value * 2", "value * 3")
    interface = (private.replace("twice(value: u64)", "twice(value: u64, bias: u64)")
                 .replace("* 3", "* 3 + bias").replace("twice(21)", "twice(21, 1)"))
    return {"format": stress.FORMAT, "seed": 0, "steps": [
        step("cold", MAIN), step("unchanged", None),
        step("private", private, write="keep-times"),  # Same size and times, other text.
        step("invalid", private.replace("print(", "print(missing + "), "fault", "E101"),
        step("recovery", private, write="replace"),
        step("interface", interface),
        step("invalid", interface.replace("twice(21, 1)", "twice(21)"), "fault", "E108")]}


class ScheduleTests(unittest.TestCase):
    def test_a_seed_gives_one_schedule_that_covers_every_scripted_edit(self):
        first = stress.plan(1, 80)
        self.assertEqual(first, stress.plan(1, 80))
        self.assertEqual(first["steps"][:30], stress.plan(1, 30)["steps"])
        self.assertNotEqual(first, stress.plan(2, 80))
        for seed in range(1, 6):
            steps = stress.plan(seed, 80)["steps"]
            self.assertEqual(len(steps), 80)
            names = {row["name"].split()[0] for row in steps}
            self.assertLessEqual({*stress.EDITS, *stress.INVALID}, names, seed)
            kinds = [row["kind"] for row in steps]
            self.assertLessEqual({"cold", "unchanged", "private", "interface", "invalid",
                                  "recovery", "token"}, set(kinds), seed)
            for index, kind in enumerate(kinds[:-1]):
                if kind == "invalid":
                    self.assertIn(kinds[index + 1], ("invalid", "recovery"), (seed, index))

    def test_valid_edits_are_independent_switches(self):
        base = stress.base_tree()
        forward = backward = base
        for name in stress.EDITS:
            forward = stress.apply(forward, stress.EDITS[name][1])
        for name in reversed(stress.EDITS):
            backward = stress.apply(backward, stress.EDITS[name][1])
        self.assertEqual(forward, backward)
        self.assertEqual(forward, stress.render(base, set(stress.EDITS)))
        with self.assertRaisesRegex(ValueError, "anchor"):
            stress.apply(forward, stress.EDITS["parameter"][1])

    def test_all_edits_together_compile_and_each_invalid_edit_has_its_code(self):
        tree = stress.render(stress.base_tree(), set(stress.EDITS))
        with tempfile.TemporaryDirectory() as directory:
            def check(files):
                stress.write_step(directory, {"files": files, "write": "in-place"})
                compile_fresh_stable(Path(directory) / "main.crk")

            check(tree)
            for name, (code, edits) in stress.INVALID.items():
                changed = stress.apply(tree, edits)
                files = {path: changed.get(path) for path in tree if changed.get(path) != tree[path]}
                with self.subTest(name):
                    with self.assertRaises(UnicodeDecodeError if code is None else Fault) as raised:
                        check(files)
                    if code is not None:
                        self.assertEqual(raised.exception.diagnostic.code, code)
                stress.write_step(directory, {"files": {path: tree[path] for path in files},
                                              "write": "in-place"})

    def test_steps_are_written_as_their_mode_says(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "graph" / "one.crk"

            def write(text, mode):
                stress.write_step(directory, {"files": {"graph/one.crk": text}, "write": mode})

            write("a", "keep-times")
            os.utime(path, ns=(5_000_000_000, 5_000_000_000))
            write("b", "keep-times")
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (b"b", 5_000_000_000))
            write("\udcff", "replace")
            self.assertEqual(path.read_bytes(), b"\xff")
            self.assertGreater(path.stat().st_mtime_ns, 5_000_000_000)
            self.assertEqual([item.name for item in path.parent.iterdir()], ["one.crk"])
            write(None, "in-place")
            self.assertFalse(path.exists())


class ComparisonTests(unittest.TestCase):
    """Every check must report the fault it is there for."""
    def setUp(self):
        self.steps = [step("cold", "a"), step("unchanged", None),
                      step("invalid", "b", "fault", "E101"), step("recovery", "a")]
        fault = {"outcome": "fault", "bundle_reused": False, "diagnostic": {
            "code": "E101", "message": "m", "file": "main.crk", "line": 1, "column": 1,
            "start": 0, "end": 1, "hint": "", "notes": [{"message": "n"}]}}
        good = {"outcome": "ok", "bundle": "1" * 64, "bundle_reused": False}
        self.reference = [good, good, fault, good]
        reused = {**good, "bundle_reused": True}
        self.records = [copy.deepcopy(record) for record in (
            good, reused, {**fault, "published_kept": True}, reused)]

    def found(self, arm="session+bundle"):
        return [(row["check"], row["step"])
                for row in stress.check_session(arm, self.steps, self.reference, self.records)]

    def test_equal_results_pass(self):
        self.assertEqual(self.found(), [])
        self.assertEqual(stress.check_reference(self.steps, self.reference), [])

    def test_each_difference_is_reported_at_its_step(self):
        def planted(step, **changes):
            self.setUp()
            record = self.records[step]
            for name, value in changes.items():
                (record if name in record else record["diagnostic"])[name] = value
            return self.found()

        self.assertEqual(planted(3, bundle="2" * 64), [("result", 3)])
        self.assertEqual(planted(2, line=2), [("diagnostic", 2)])
        self.assertEqual(planted(2, hint="h"), [("diagnostic", 2)])
        self.assertEqual(planted(2, notes=[]), [("diagnostic-notes", 2)])
        self.assertEqual(planted(2, published_kept=False), [("transaction", 2)])
        self.assertEqual(planted(3, bundle_reused=False), [("bundle-reuse", 3)])
        self.assertEqual(planted(0, bundle_reused=True), [("bundle-reuse", 0)])
        self.setUp()
        self.records[2] = dict(self.records[3])  # The old bundle for a broken program.
        # Having served that, reusing the bundle for the repaired program is wrong too.
        self.assertEqual(self.found(), [("result", 2), ("bundle-reuse", 2), ("bundle-reuse", 3)])

    def test_the_arm_without_bundle_reuse_may_never_reuse_one(self):
        self.assertEqual(self.found("session"), [("bundle-reuse", 1), ("bundle-reuse", 3)])

    def test_the_reference_must_match_the_schedule(self):
        def check(expect, code, record):
            rows = stress.check_reference([step("x", "a", expect, code)], [record])
            return [row["check"] for row in rows]

        ok, fault = self.reference[0], self.reference[2]
        crash = {"outcome": "error", "diagnostic": {"code": "KeyError", "message": "x"}}
        self.assertEqual(check("ok", None, fault), ["schedule"])
        self.assertEqual(check("fault", "E101", ok), ["schedule"])
        self.assertEqual(check("fault", "E102", fault), ["schedule"])
        self.assertEqual(check("fault", None, crash), [])
        self.assertEqual(check("any", None, fault) + check("any", None, ok), [])
        self.assertEqual(check("any", None, crash), ["compiler-crash"])

    def test_coverage_separates_joined_results_from_whole_program_fallback(self):
        module = dict(checked=1, reused=2, fallback=None)
        fallback = dict(checked=0, reused=0, fallback="C interface")
        for record in self.records:
            record["module"] = fallback
            record["published_kept"] = True
        self.records[0].update(module=module, ir_verified=True, body_hits=3, eligible_bodies_emitted=2)
        emitted = copy.deepcopy(self.records)

        def replay():
            return stress._check_compile_replay(Path("."), self.steps, self.reference, emitted,
                                                {"records": self.records})

        failures, coverage = replay()
        self.assertEqual(failures, [])
        self.assertEqual(coverage["verified_ir"], 1)
        self.assertEqual(coverage["body_hits"], 3)
        self.assertEqual(coverage["eligible_bodies_emitted"], 2)
        self.assertEqual(coverage["fallback_bundles"], 2)
        self.assertEqual(coverage["reuse_requests"], 1)
        del self.records[0]["body_hits"]
        self.assertEqual(replay()[0][0]["check"], "body-counts")
        self.records[0].update(ir_verified=False, body_hits=3)
        self.records[1].update(ir_verified=True, body_hits=0, eligible_bodies_emitted=0)
        self.records[3]["published_kept"] = False
        emitted[3]["module"] = module
        self.assertEqual([(row["check"], row["step"]) for row in replay()[0]], [
            ("joined-ir", 0), ("joined-ir", 1), ("transaction", 3), ("module-coverage", 3)])

    def test_bundle_differences_name_the_changed_component_and_order(self):
        with tempfile.TemporaryDirectory() as directory:
            bundles = Path(directory)
            base = ["source", {"x": 1, "y": 2}, "header", {"a": "aaa", "b": "bbb"}, "entry"]

            def save(digest, parts):
                with gzip.open(bundles / f"{digest}.json.gz", "wt", encoding="utf-8") as stream:
                    json.dump(parts, stream)
                return {"outcome": "ok", "bundle": digest}

            reference = save("before", base)
            for index, value, detail in ((0, "new", "source"),
                                         (1, {"y": 2, "x": 1}, "manifest keys or order"),
                                         (2, "new", "native header"),
                                         (3, {"a": "aaa", "b": "bad"}, "native modules [b]"),
                                         (3, {"b": "bbb", "a": "aaa"}, "native modules keys or order"),
                                         (4, "new", "native entry")):
                changed = base.copy()
                changed[index] = value
                check, message = stress.compare(reference, save("after", changed), bundles=bundles)
                self.assertEqual(check, "result")
                self.assertIn("first difference in " + detail, message)

    def test_percentiles_are_measured_values(self):
        self.assertEqual(stress.distribution(range(1, 101)), {
            "count": 100, "min": 1, "p50": 50, "p90": 90, "p99": 99, "max": 100})
        self.assertEqual(set(stress.distribution([7]).values()), {1, 7})


class RunTests(unittest.TestCase):
    def run_small(self, directory, **options):
        schedule = Path(directory) / "small.json"
        schedule.write_text(json.dumps(small_schedule()))
        return stress.run(Path(directory) / "out", replay=schedule, **options)

    def test_every_arm_agrees_and_reports_latency_and_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.run_small(directory, cold=2, rounds=2)
            output = Path(directory) / "out"
            self.assertEqual(report["failures"], [])
            self.assertEqual(json.loads((output / "report.json").read_text()), report)
            self.assertIn("## Failures: 0", (output / "report.md").read_text())
            self.assertEqual(list((output / "bundles").iterdir()), [])
            records = json.loads((output / "workers" / "module-0.result.json").read_text())["records"]
            for number in (3, 6):
                self.assertTrue(records[number]["published_kept"])
                self.assertIsNotNone(records[number]["module"]["fallback"])
            self.assertEqual(records[4]["bundle"], records[2]["bundle"])
            self.assertGreater(records[4]["module"]["reused"], 0)
            with self.assertRaisesRegex(ValueError, "absent or empty"):
                stress.run(output)
        self.assertEqual(report["distinct_bundles"], 3)
        self.assertEqual(report["codes"], ["E101", "E108"])
        self.assertEqual(report["bundles_reused"], {"session": 0, "session+bundle": 2})
        self.assertEqual(len(report["cold_processes"]), 2)
        for row in report["module_reuse"]:
            self.assertGreater(row["reused"], 0)
            self.assertEqual(sum(row["fallbacks"].values()), 2)
        for arm in (stress.FRESH, *stress.ARMS):
            self.assertEqual(report["latency_ns"][arm]["all warm"]["count"], 12)
            self.assertGreater(report["latency_ns"][arm]["cold"]["min"], 0)
            self.assertGreater(report["memory"][arm][1]["peak_kib"], 0)

    def test_scalar_export_replay_exercises_both_module_contracts(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.run_small(directory, cold=0, scalar_exports=True, verify_module_compile=True)
            self.assertTrue(report["scalar_exports"])
            self.assertEqual(report["failures"], [])
            coverage = report["module_compile_verification"]
            self.assertEqual(coverage["verified_ir"], 5)
            self.assertEqual(coverage["fallback_bundles"], 0)
            output = Path(directory) / "out" / "workers"
            records = json.loads((output / "module-compile.result.json").read_text())["records"]
            self.assertTrue(all(row["body_hits"] == 0 for row in records if row.get("ir_verified")))
            for index in (3, 6):
                self.assertTrue(records[index]["published_kept"])
            self.assertEqual(records[2]["bundle"], records[4]["bundle"])

    def test_inspectable_replay_checks_repair_public_edits_and_reversal_outside_timing(self):
        with tempfile.TemporaryDirectory() as directory:
            schedule = small_schedule()
            schedule["steps"].append(step("recovery", MAIN, write="replace"))
            source = Path(directory) / "schedule.json"
            source.write_text(json.dumps(schedule))
            output = Path(directory) / "out"
            report = stress.run(output, replay=source, cold=0, verify_module_compile=True)
            self.assertEqual(report["failures"], [])
            coverage = report["module_compile_verification"]
            self.assertEqual(coverage["verified_ir"], 6)
            self.assertEqual(coverage["fallback_bundles"], 0)
            self.assertGreater(coverage["reuse_requests"], 0)
            self.assertNotIn(stress.MODULE_COMPILE, report["latency_ns"])
            self.assertNotIn(stress.MODULE_COMPILE, report["memory"])
            records = json.loads((output / "workers" / "module-compile.result.json").read_text())["records"]
            self.assertEqual(records[0]["bundle"], records[-1]["bundle"])
            self.assertEqual(records[4]["bundle"], records[2]["bundle"])
            for index, row in enumerate(records):
                self.assertNotIn("latency_ns", row)
                if index in (3, 6):
                    self.assertTrue(row["published_kept"])
                    self.assertNotIn("ir_verified", row)
                else:
                    self.assertTrue(row["ir_verified"])
            self.assertIn("6 joined IR results", (output / "report.md").read_text())

    def test_module_reuses_unchanged_dependencies_after_a_pinned_private_edit(self):
        original = stress.plan(1, 1)["steps"][0]
        changed = stress.apply(original["files"], stress.EDITS["loop-constant"][1])
        edit = {"kind": "private", "name": "loop-constant on", "expect": "ok",
                "code": None, "write": "keep-times",
                "files": {"pipeline/evaluator.crk": changed["pipeline/evaluator.crk"]}}
        steps = [original, edit]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            fresh = stress._launch(output, "fresh", stress.FRESH, steps)["records"]
            records = stress._launch(output, "module", stress.MODULE, steps)["records"]
        self.assertEqual(stress.check_reference(steps, fresh), [])
        self.assertEqual(stress.check_session(stress.MODULE, steps, fresh, records), [])
        self.assertEqual(records[0]["module"]["reused"], 0)
        self.assertIsNone(records[1]["module"]["fallback"])
        self.assertGreater(records[1]["module"]["checked"], 0)
        self.assertGreater(records[1]["module"]["reused"], 0)

    def test_an_edit_the_session_misses_fails_the_run(self):
        with tempfile.TemporaryDirectory() as directory:
            report = self.run_small(directory, cold=0, plant_stale=2)
            kept = len(list((Path(directory) / "out" / "bundles").iterdir()))
        found = [(row["check"], row["arm"], row["step"]) for row in report["failures"]]
        self.assertEqual(found, [("result", "session", 2), ("result", "session+bundle", 2),
                                 ("bundle-reuse", "session+bundle", 2),
                                 # The missed text returns: new to this session only.
                                 ("bundle-reuse", "session+bundle", 4),
                                 ("result", "module", 2)])
        self.assertEqual(kept, 2)


if __name__ == "__main__":
    unittest.main()

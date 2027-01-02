"""The benchmark of private edits, tools/bench/benchmark_private_edits.py."""
import contextlib
from dataclasses import replace
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.incremental import module_c
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.support.compiler_profile import active
from tools.bench import benchmark_private_edits as bench, private_edit_evidence as evidence

LEAF = "export fn twice(value: i32) -> i32 { return value * 2 }\nfn loud() { unsafe { print(1) } }\n"
MAIN = "import leaf.{twice}\nfn main() { print(twice(21)) }\n"


def small(folder):
    folder.mkdir()
    (folder / "leaf.crk").write_text(LEAF)
    (folder / "main.crk").write_text(MAIN)
    return folder / "main.crk", {"body": (("leaf.crk", "value * 2", "value + value"),)}


class PrivateEditBenchmarkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        projects = patch.dict(bench.PROJECTS, {"small": small})
        projects.start()
        self.addCleanup(projects.stop)

    def measure(self, **options):
        return bench.measure({**bench.prepare("small", self.folder / "small"), "samples": 1, **options})

    def test_process_clock_surrounds_original_counter_and_elapsed_samples(self):
        calls = []

        def clock(label, values):
            ticks = iter(values)

            def tick():
                calls.append(label)
                return next(ticks)
            return tick

        def request(store):
            calls.append(store)
            return "checked", "bundle"

        with patch.object(bench, "time") as timer, patch.object(bench, "InstructionCounter") as counter:
            timer.perf_counter_ns.side_effect = clock("elapsed", (100, 7100))
            timer.process_time_ns.side_effect = clock("cpu", (90, 3090))
            counter.snapshot.side_effect = clock("instructions", (10, 500))
            self.assertEqual(bench._timed_request(request, "store", counter),
                             ("checked", "bundle", 10, 500, 7000, 3000))
        self.assertEqual(calls, ["cpu", "instructions", "elapsed", "store", "elapsed", "instructions", "cpu"])

    def test_every_edit_still_fits_its_project(self):
        for name in (*bench.APP_EDITS, "edit-reuse", "generated"):
            for edit in bench.prepare(name, self.folder / name)["edits"]:
                with self.subTest(name, edit=edit["name"]):
                    self.assertEqual((self.folder / name).joinpath("bench" if name == "generated" else "", edit["file"]).read_text(), edit["old"])
                    self.assertNotEqual(edit["old"], edit["new"])

    def test_an_edit_that_no_longer_fits_is_named(self):
        errors = io.StringIO()
        with patch.dict(bench.KV_EDITS, {"main.crk": (("main.crk", "gone", "new"),)}), contextlib.redirect_stderr(errors):
            self.assertEqual(bench.main(["--projects", "kv"]), 1)
        self.assertRegex(errors.getvalue(), "kv, edit main.crk: .*'gone'")

    def test_only_the_edited_module_is_checked_again(self):
        found = self.measure()
        self.assertEqual(found["failures"], [])
        self.assertNotIn("body_checks", found)
        rechecked = {label: row["rechecked"] for label, row in found["requests"].items()}
        self.assertEqual(rechecked["no change"], [[]])
        self.assertEqual(rechecked["body"], [["leaf.crk"]])
        self.assertLessEqual({"leaf.crk", "main.crk"}, set(rechecked["cold"][0]))
        self.assertGreater(found["memory"]["after_edit_bytes"], 0)
        self.assertEqual(found["counter_unavailable"] is None, bool(found["requests"]["body"]["instructions"]))

    def test_emitted_c_and_profile_include_the_edit_and_reversal(self):
        found = self.measure(emit_c=True, profile_passes=True, collection="off")
        self.assertEqual(found["failures"], [])
        self.assertEqual(len(found["requests"]["body"]["collection_ms"]), 2)
        self.assertEqual(set(found["memory"]["by_edit"]["body"]), {"new", "old"})
        # Four timed requests, three untimed comparisons, two pass profiles and one repair.
        self.assertEqual(found["answers_compared"], 10)
        profiles = found["passes"]["body"]
        self.assertEqual([profile["direction"] for profile in profiles], ["new", "old"])
        for profile in profiles:
            self.assertLessEqual({"checking", "specialization", "lower", "C emission"},
                                 {event["phase"] for event in profile["events"]})
            times, counts = evidence.emission_row(profile)
            self.assertEqual(sum(times[:-1]), times[-1])
            self.assertGreater(counts[-1], 0)

    def test_first_store_pass_uses_fresh_verification_before_repeat_profiles(self):
        config = bench.prepare("small", self.folder / "small")
        config["edits"][0]["name"] = "store.crk"
        stores, profiled = [], []
        emit = module_c.emit

        def observe(store):
            stores.append(store)
            if active() is not None:
                profiled.append((store, stores.count(store)))
            return emit(store)

        with patch.object(module_c, "emit", observe):
            found = bench.measure({**config, "project": "kv", "samples": 1, "emit_c": True, "profile_passes": True})
        self.assertFalse(found["failures"])
        self.assertEqual(found["answers_compared"], 10)
        self.assertEqual(found["first_store_pass"]["direction"], "new")
        first, repeat, undo = profiled
        self.assertIsNot(first[0], stores[0])
        self.assertEqual([first, repeat, undo], [(first[0], n) for n in (2, 4, 5)])

    def test_pass_profile_only_bundle_drift_fails_in_both_directions(self):
        original = module_c.emit

        def drift(store):
            emitted = original(store)
            if active() is None:
                return emitted
            # The single-file source still agrees. Only a native fragment differs.
            return replace(emitted, native_modules={**emitted.native_modules, "unexpected": "extra"})

        with patch.object(module_c, "emit", drift):
            found = self.measure(emit_c=True, profile_passes=True)
        self.assertEqual(found["failures"], [
            "body: the C bundle of request pass profile body new differs from a fresh compilation",
            "original: the C bundle of request pass profile body old differs from a fresh compilation",
        ])
        self.assertEqual(len(found["requests"]["body"]["ms"]), 2)

    def test_profiles_concrete_bodies_by_definition_and_counts_closures_once(self):
        def with_closure(folder):
            folder.mkdir()
            (folder / "helper.crk").write_text(
                "pub fn same(comptime T: Type, value: T) -> T { return value }\n"
                "pub fn apply(comptime T: Type, value: T, f: ref fn(T) -> T) -> T { return f(value) }\n")
            (folder / "main.crk").write_text(
                "import helper.{apply, same}\n"
                "fn main() { print(apply(i32, same(i32, 21), fn [](x: i32) -> i32 { "
                "if x == 0 { return 0 } return x * 2 })) }\n")
            return folder / "main.crk", {"body": (("main.crk", "x * 2", "x + x"),)}

        with patch.dict(bench.PROJECTS, {"small": with_closure}):
            found = self.measure(emit_c=True, profile_bodies=True, collection="off")

        self.assertEqual(found["failures"], [])
        self.assertEqual(found["requests"]["body"]["rechecked"], [["main.crk"]])
        rows = found["body_checks"]["body"]
        self.assertEqual([row["direction"] for row in rows], ["new", "old"])
        for row in rows:
            with self.subTest(direction=row["direction"]):
                modules = row["modules"]
                self.assertIn("helper.crk", modules, modules)
                self.assertIn("main.crk", modules, modules)
                helper = modules["helper.crk"]["concrete"]
                main = modules["main.crk"]["source"]
                self.assertEqual((helper["checks"], helper["closure_checks"]), (1, 0))
                imported_source = modules["helper.crk"]["source"]
                self.assertEqual(imported_source["closure_checks"], 1)
                self.assertLessEqual(0, imported_source["closure_cpu_ns"])
                self.assertLessEqual(imported_source["closure_cpu_ns"], imported_source["cpu_ns"])
                self.assertEqual((main["checks"], main["closure_checks"]), (2, 1))
                self.assertGreaterEqual(helper["cpu_ns"], 0)
                self.assertGreaterEqual(main["closure_cpu_ns"], 0)
                self.assertLessEqual(main["closure_cpu_ns"], main["cpu_ns"])

    def test_emitting_stale_c_fails_even_when_the_edited_module_was_checked(self):
        original = module_c.emit
        bundles = {}

        def stale(store):
            emitted = original(store)
            return bundles.setdefault(store, emitted)

        with patch.object(module_c, "emit", stale):
            found = self.measure(emit_c=True)
        self.assertIn("body: the C bundle of request body differs from a fresh compilation", found["failures"])
        self.assertEqual(found["requests"]["body"]["rechecked"], [["leaf.crk"]])

    def test_a_store_that_misses_an_edit_fails(self):
        with patch.object(ModuleStore, "_current", lambda self, known: True): found = self.measure()
        self.assertIn("body: leaf.crk was not checked again", found["failures"])

    def test_a_store_that_loses_a_warning_fails(self):
        real = ModuleStore.check_modules

        def quiet(store):
            found = real(store)
            found.warnings = []
            return found
        with patch.object(ModuleStore, "check_modules", quiet): found = self.measure()
        self.assertIn("original: the warnings of request cold are not those of the ordinary check", found["failures"])
        self.assertIn("body: the warnings of request body are not those of the ordinary check", found["failures"])

    def test_profile_summary_groups_exclusive_cost_per_direction(self):
        def event(phase, ms):
            return {"phase": phase, "exclusive_ns": ms * 1_000_000, "inclusive_ns": 99_000_000}

        run = {"passes": {"leaf.crk": [
            {"direction": "new", "events": [event("check", 3), event("emit", 4), event("check", 2)]},
            {"direction": "old", "events": [event("emit", 1)]},
        ]}}
        lines = bench.describe_passes({"projects": {"small": {"candidate": [run]}}})
        self.assertIn("| small | candidate | 1 | leaf.crk | edit | check 5.0, emit 4.0 |", lines)
        self.assertIn("| small | candidate | 1 | leaf.crk | undo | emit 1.0 |", lines)
        self.assertFalse(bench.describe_passes({"projects": {"small": {"candidate": [{}]}}}))

    def test_body_summary_separates_edited_file_and_other_body_checks(self):
        def row(count, ms, closures=0):
            return {"checks": count, "cpu_ns": ms * 1_000_000, "closure_cpu_ns": closures * 1_000_000}

        modules = {"leaf.crk": {"source": row(2, 9, 3)},
                   "main.crk": {"source": row(1, 4), "concrete": row(1, 3)},
                   "<compiler>/core/map.crk": {"source": row(3, 5, 2)}}
        profiles = [{"direction": "new", "file": "leaf.crk", "modules": modules},
                    {"direction": "old", "file": "leaf.crk", "modules": {}}]
        run = {"body_checks": {"body": profiles}}
        lines = bench.describe_bodies({"projects": {"small": {"candidate": [run]}}})
        self.assertIn("| small | candidate | 1 | body | edit | source | 2 | 9.000 | "
                      "4 | 9.000 | 2.000 | `<compiler>/core/map.crk` (5.000) |", lines)
        self.assertIn("| small | candidate | 1 | body | edit | concrete | 0 | 0.000 | "
                      "1 | 3.000 | 0.000 | `main.crk` (3.000) |", lines)
        self.assertIn("| small | candidate | 1 | body | undo | source | 0 | 0.000 | 0 | 0.000 | 0.000 | — |", lines)
        self.assertFalse(bench.describe_bodies({"projects": {"small": {"candidate": [{}]}}}))

    def test_two_trees_and_the_written_samples(self):
        printed, path = io.StringIO(), self.folder / "out/report.json"
        with patch.object(bench, "PROJECTS", {"small": small}), contextlib.redirect_stdout(printed):
            self.assertEqual(bench.main(["--base", str(ROOT), "--projects", "small", "--samples", "1", "--rounds", "1",
                                         "--profile-bodies", "--json", str(path)]), 0, printed.getvalue())
        report = json.loads(path.read_text())
        self.assertEqual({arm: len(rows) for arm, rows in report["projects"]["small"].items()}, {"base": 1, "candidate": 1})
        self.assertTrue(report["profile_bodies"])
        for rows in report["projects"]["small"].values():
            self.assertIn("body", rows[0]["body_checks"])
        self.assertIn("1 of 2: leaf.crk", printed.getvalue())
        # Without counts the table still has the times.
        for rows in report["projects"]["small"].values():
            for row in rows[0]["requests"].values(): row["instructions"] = []
            rows[0]["counter_unavailable"] = "refused"
        text = bench.describe(report)
        self.assertIn("| small | body | n/a | n/a | n/a |", text)
        self.assertIn("| small | candidate | 1 | body | edit | source |", text)
        self.assertIn("No instruction counts: refused", text)
        report["failures"] = ["small: wrong"]
        self.assertIn("FAILED small: wrong", bench.describe(report))


if __name__ == "__main__":
    unittest.main()

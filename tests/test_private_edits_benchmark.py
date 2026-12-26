"""The benchmark of private edits, tools/bench/benchmark_private_edits.py."""
import contextlib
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
from tools.bench import benchmark_private_edits as bench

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

    def test_every_edit_still_fits_its_project(self):
        for name in ("kv", "edit-reuse", "generated"):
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
        profiles = found["passes"]["body"]
        self.assertEqual([profile["direction"] for profile in profiles], ["new", "old"])
        for profile in profiles:
            self.assertLessEqual({"checking", "specialization", "lower", "C emission"},
                                 {event["phase"] for event in profile["events"]})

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

    def test_two_trees_and_the_written_samples(self):
        printed, path = io.StringIO(), self.folder / "out/report.json"
        with patch.object(bench, "PROJECTS", {"small": small}), contextlib.redirect_stdout(printed):
            self.assertEqual(bench.main(["--base", str(ROOT), "--samples", "1", "--rounds", "1", "--json", str(path)]), 0, printed.getvalue())
        report = json.loads(path.read_text())
        self.assertEqual({arm: len(rows) for arm, rows in report["projects"]["small"].items()}, {"base": 1, "candidate": 1})
        self.assertIn("1 of 2: leaf.crk", printed.getvalue())
        # Without counts the table still has the times.
        for rows in report["projects"]["small"].values():
            for row in rows[0]["requests"].values(): row["instructions"] = []
            rows[0]["counter_unavailable"] = "refused"
        text = bench.describe(report)
        self.assertIn("| small | body | n/a | n/a | n/a |", text)
        self.assertIn("No instruction counts: refused", text)
        report["failures"] = ["small: wrong"]
        self.assertIn("FAILED small: wrong", bench.describe(report))


if __name__ == "__main__":
    unittest.main()

"""Exclusion triage is separate from signed-off release evidence."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts import review_release_exclusions as review
from scripts.ci_windows_focus import EXPORT_PROBES


class ReviewExclusionsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.windows = "units 0/4 (windows-latest)"
        self.linux = "units (x64 shards 0 4 8) / phase"
        skip = {"test": "tests.test_a.C.test_a", "reason": "unknown fixture"}
        self.report = {"revisions": {"nightly": {"tree": "tree"}},
                       "issues": ["macOS cancelled"],
                       "skip_review": {"tree": "tree", "exclusions": [
                           {"job": self.windows, **skip, "justification": ""}]},
                       "platform_reports": {self.windows: self.bundle(1, "junit.xml",
                           b'<testsuite><testcase classname="tests.test_a.C" name="test_b"/></testsuite>', [skip])},
                       "linux_reports": {}}

    def bundle(self, index, filename, data, skips):
        path = self.directory / f"{index}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(filename, data)
        return {"artifact": index, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "job": index + 10, "skips": skips}

    def test_exact_test_identity_and_complete_pass_only(self):
        for name, subs, copies, expected in (
                ("test_a.C.test_a", [], 1, [self.linux]),
                ("test_b.C.test_a", [], 1, []),
                ("test_a.C.test_a", [{"outcome": "skipped"}], 1, []),
                ("test_a.C.test_a", [], 2, [])):
            with self.subTest(name=name, subs=subs, copies=copies):
                unit = {"id": name, "outcome": "ok", "subtests": subs}
                data = json.dumps({"unit_inventory": {"outcomes": [unit] * copies}})
                self.report["linux_reports"][self.linux] = self.bundle(2, "ci/units-shard-0.json", data, [])
                result = review.review(self.report, self.directory)
                self.assertEqual(result["issues"], ["macOS cancelled"])
                self.assertNotIn("skip_review", result)
                group, = result["groups"]
                self.assertEqual(group["category"], "unexplained skip")
                self.assertEqual(group["cases"][0]["other_host_passes"], expected)

    def test_detects_mismatched_review_and_artifact(self):
        self.report["skip_review"]["tree"] = "other"
        with self.assertRaisesRegex(ValueError, "tree mismatch"):
            review.review(self.report, self.directory)
        self.report["skip_review"]["tree"] = "tree"
        self.report["skip_review"]["exclusions"].clear()
        with self.assertRaisesRegex(ValueError, "inventory mismatch"):
            review.review(self.report, self.directory)
        (self.directory / "1.zip").write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "digest differs"):
            review.review(self.report, self.directory)

    def test_required_and_untraced_cases_take_precedence(self):
        case = {"test": sorted(review.TEAM_CASES)[0], "reason": "needs Wasmtime Python bindings"}
        self.assertEqual(review.category("Windows", case), "required test blocked")
        case = {"test": "tests.test_a.C.test_a", "reason": "platform gap on win32: not yet traced"}
        self.assertEqual(review.category("Windows", case), "unexplained failure")

    def test_windows_exports_are_required_and_visible_even_without_receipts(self):
        passed, skipped, missing = (test.removeprefix("tests.") for test in EXPORT_PROBES)
        skip = {"job": self.windows, "test": "tests." + skipped, "reason": "needs Wasmtime"}
        rows = review.operation_review({passed: [self.windows]}, [skip])
        exports = [row for row in rows if row["operation"] == "Wasm C exports"]
        self.assertEqual({row["host"] for row in exports}, {"Windows"})
        self.assertEqual({row["test"]: row["status"] for row in exports},
                         {passed: "passed", skipped: "excluded", missing: "missing"})
        self.assertEqual(review.category("Windows", skip), "required test blocked")
        self.assertEqual(review.category("macOS", skip), "Wasmtime dependency")

    def test_operation_rows_distinguish_missing_and_excluded_hosts(self):
        mac = "units and corpus 0/2 (macos-latest)"
        test = review.OPERATIONS["file expiry with sibling"]
        skip = {"job": self.windows, "test": "tests." + test, "reason": "needs POSIX file grants"}
        rows = review.operation_review({test: [self.linux, mac, mac]}, [skip])
        observed = {row["host"]: row for row in rows if row["test"] == test}
        self.assertEqual(observed["Windows"]["status"], "excluded")
        self.assertEqual(observed["Windows"]["exclusion_indices"], [0])
        self.assertEqual(observed["Windows"]["passing_jobs"], [])
        self.assertEqual(observed["Linux x64"]["status"], "passed")
        self.assertEqual(observed["Linux x64"]["passing_jobs"], [self.linux])
        self.assertEqual(observed["Linux arm64"]["status"], "missing")
        self.assertEqual(observed["macOS"]["status"], "duplicate")
        self.assertEqual(review.category("macOS", {"test": "test.A", "reason": "needs Windows directory grant refusal"}),
                         "other host facilities")

    def test_exclusion_cannot_be_cancelled_by_another_shard(self):
        test = review.OPERATIONS["directory write"]
        skip = {"job": self.windows, "test": "tests." + test, "reason": "no adapter"}
        rows = review.operation_review({test: ["units 1/4 (windows-latest)"]}, [skip])
        row, = [r for r in rows if r["test"] == test and r["host"] == "Windows"]
        self.assertEqual(row["status"], "conflicting")
        self.assertEqual(row["exclusion_indices"], [0])

    def test_missing_platform_keeps_all_scoped_team_requirements_visible(self):
        result = review.review(self.report, self.directory)
        rows = [r for r in result["unit_operations"] if r["host"] == "macOS"]
        self.assertTrue(all(r["status"] == "missing" for r in rows))
        self.assertEqual({r["test"] for r in rows if r["operation"] == "scoped team"},
                         {t.removeprefix("tests.") for t in review.TEAM_CASES})

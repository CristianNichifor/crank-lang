"""Same-commit discovery, job timings and installed-tool coverage from synthetic reports."""
from collections import Counter
import io
import json
import unittest
from unittest.mock import patch

from scripts import check_release_evidence as evidence, ci_host_evidence


RELOCATED = "test_local_install.LocalInstallTests.test_relocated_install"
WORKSPACE = "test_local_install.LocalInstallTests.test_installed_workspace_uses_member_entries_and_native_limits"
REPAIR = "test_package_client.PackageClientTests.test_installed_check_tracks_import_repair_with_a_locked_package"


def passed(test):
    return {"test": test, "status": "passed", "reasons": []}


class HostRunTests(unittest.TestCase):
    def test_select_latest_manual_dev_runs_without_falling_back_on_failure(self):
        def row(host, number, **extra):
            return dict({"databaseId": number, "event": "workflow_dispatch", "headBranch": "dev",
                         "headSha": "a" * 40, "workflowName": ci_host_evidence.WORKFLOWS[host],
                         "createdAt": f"2026-01-01T00:00:0{number}Z"}, **extra)

        rows = [row("Linux", 1), row("Windows", 3, conclusion="failure"), row("Windows", 2),
                row("macOS", 4, headSha="b" * 40), row("macOS", 5, headBranch="other"),
                row("macOS", 6, event="schedule")]
        with patch.object(ci_host_evidence.subprocess, "check_output", return_value=json.dumps(rows)):
            with self.assertRaisesRegex(ValueError, "macOS"):
                ci_host_evidence.discover("a" * 40)
        rows.append(row("macOS", 7))
        with patch.object(ci_host_evidence.subprocess, "check_output", return_value=json.dumps(rows)):
            self.assertEqual(ci_host_evidence.discover("a" * 40), {"Linux": 1, "Windows": 3, "macOS": 7})

    def test_wait_and_execution_match_job_id_and_omit_unstarted_jobs(self):
        run = {"databaseId": 15, "jobs": [
            {"databaseId": number, "name": "tests", "status": "completed", "conclusion": outcome}
            for number, outcome in [(21, "failure"), (22, "cancelled"), (23, "success")]]}
        row = dict(created_at="2026-01-01T12:00:00Z", started_at="2026-01-01T12:03:00Z",
                   completed_at="2026-01-01T12:03:10Z")
        data = {"jobs": [dict(row, id=22, steps=[]), dict(row, id=21, steps=[{"name": "setup"}])]}
        with patch.object(ci_host_evidence.subprocess, "check_output", return_value=json.dumps(data)):
            results = ci_host_evidence.job_timings(run)
        self.assertEqual(results[0], dict(job=21, name="tests", status="failure",
                                          queue_seconds=180, execution_seconds=10))
        for result in results[1:]:
            self.assertIsNone(result["queue_seconds"])
            self.assertIsNone(result["execution_seconds"])

    def test_receipt_failure_keeps_telemetry_and_returns_failure(self):
        args = ["ci_host_evidence", "--discover"]
        ids = {"Linux": 1, "macOS": 2, "Windows": 3}
        with (patch.object(ci_host_evidence.sys, "argv", args),
              patch.object(ci_host_evidence.evidence, "git_oid", return_value="a" * 40),
              patch.object(ci_host_evidence, "discover", return_value=ids),
              patch.object(ci_host_evidence.subprocess, "check_output", return_value=b'{"jobs":[]}'),
              patch.object(ci_host_evidence, "job_timings", side_effect=[[{"job": 1}], OSError("offline"), []]),
              patch.object(ci_host_evidence, "collect", side_effect=ValueError("missing receipt")),
              patch.object(ci_host_evidence.sys, "stdout", io.StringIO()) as out):
            self.assertEqual(ci_host_evidence.main(), 1)
        report = json.loads(out.getvalue())
        self.assertFalse(report["ok"])
        self.assertEqual(report["issues"], ["missing receipt"])
        self.assertEqual(report["job_timings"]["Linux"], [{"job": 1}])
        self.assertEqual(len(report["timing_errors"]), 1)


class InstalledToolEvidenceTests(unittest.TestCase):
    def test_junit_only_counts_exact_cases_and_keeps_each_exclusion(self):
        xml = b'''<testsuites><testsuite tests="4" skipped="2" errors="0" failures="0">
          <testcase classname="tests.test_local_install.LocalInstallTests" name="test_relocated_install"/>
          <testcase classname="tests.test_local_install.LocalInstallTests"
                    name="test_installed_workspace_uses_member_entries_and_native_limits">
            <skipped message="missing native SDK"/>
            <skipped message="missing linker"/>
          </testcase>
          <testcase classname="tests.other.LocalInstallTests" name="test_relocated_install"/>
        </testsuite></testsuites>'''
        installed, skips = [], []
        evidence.junit(xml, Counter(), skips, set(), installed=installed)
        reasons = ["missing native SDK", "missing linker"]
        self.assertCountEqual(installed, [
            passed(RELOCATED), {"test": WORKSPACE, "status": "skipped", "reasons": reasons}])
        self.assertEqual(skips, [{"test": "tests." + WORKSPACE, "reason": reason} for reason in reasons])

    def test_linux_skipped_subtest_overrides_successful_parent(self):
        subtest = {"id": RELOCATED + " (backend='native')", "outcome": "skipped", "reason": "no clang"}
        inventory = {"fixture_events": [], "outcomes": [
            {"id": RELOCATED, "outcome": "ok", "subtests": [subtest]},
            {"id": WORKSPACE, "outcome": "ok", "subtests": []},
            {"id": RELOCATED + "_other", "outcome": "ok", "subtests": []},
        ]}
        installed, skips = [], []
        evidence.linux_units(inventory, Counter(), skips, installed=installed)
        self.assertCountEqual(installed, [
            {"test": RELOCATED, "status": "skipped", "reasons": ["no clang"]}, passed(WORKSPACE)])
        self.assertEqual(skips, [{"test": subtest["id"], "reason": "no clang", "outcome": "skipped"}])

    def report(self):
        def job(number):
            return {"job": number, "installed_tools": [passed(test) for test in evidence.INSTALLED_CASES]}

        return {"ok": True, "issues": [], "linux_reports": {
            evidence.shard_jobs("x64")["units", 0][0]: job(11),
            evidence.shard_jobs("arm64")["units", 0][0]: job(12),
        }, "platform_reports": {
            "units and corpus 0/2 (macos-latest)": job(13),
            "units 0/4 (windows-latest)": job(14),
        }}

    def test_package_repair_receipts_from_both_runners(self):
        installed = []
        inventory = {"fixture_events": [], "outcomes": [{"id": REPAIR, "outcome": "ok"}]}
        evidence.linux_units(inventory, Counter(), [], installed=installed)
        self.assertEqual(installed, [passed(REPAIR)])
        xml = b'''<testsuites><testsuite tests="1" skipped="0" errors="0" failures="0">
          <testcase classname="tests.test_package_client.PackageClientTests"
                    name="test_installed_check_tracks_import_repair_with_a_locked_package"/>
        </testsuite></testsuites>'''
        installed = []
        evidence.junit(xml, Counter(), [], set(), installed=installed)
        self.assertEqual(installed, [passed(REPAIR)])

    def test_complete_requires_all_installed_checks_on_each_host(self):
        report = self.report()
        ci_host_evidence.check_installed_tools(report)
        self.assertTrue(report["installed_tools_complete"])
        for cases in report["installed_tools"].values():
            self.assertCountEqual(cases, evidence.INSTALLED_CASES)
            self.assertEqual(cases[REPAIR]["status"], "passed")
        # Otherwise successful jobs cannot compensate for a missing package check.
        job = report["platform_reports"]["units 0/4 (windows-latest)"]
        job["installed_tools"].remove(passed(REPAIR))
        ci_host_evidence.check_installed_tools(report)
        self.assertFalse(report["ok"])
        self.assertFalse(report["installed_tools_complete"])
        self.assertEqual(report["installed_tools"]["Windows"][REPAIR]["status"], "absent")

    def test_host_exclusion_is_visible_without_affecting_other_hosts(self):
        report = self.report()
        windows = report["platform_reports"]["units 0/4 (windows-latest)"]
        item = next(case for case in windows["installed_tools"] if case["test"] == WORKSPACE)
        item.update(status="skipped", reasons=["no SDK"])
        ci_host_evidence.check_installed_tools(report)
        self.assertTrue(report["ok"], report["issues"])
        self.assertFalse(report["installed_tools_complete"])
        matrix = report["installed_tools"]
        self.assertEqual(set(matrix), {"Linux x64", "Linux arm64", "macOS", "Windows"})
        for host, job in (("Linux x64", 11), ("Linux arm64", 12), ("macOS", 13), ("Windows", 14)):
            expected = {"status": "passed", "jobs": [job], "reasons": []}
            self.assertEqual(matrix[host][RELOCATED], expected)
            if host == "Windows":
                expected.update(status="skipped", reasons=["no SDK"])
            self.assertEqual(matrix[host][WORKSPACE], expected)

    def test_duplicate_on_one_host_cannot_supply_another_hosts_missing_case(self):
        report = self.report()
        job = report["linux_reports"][evidence.shard_jobs("arm64")["units", 0][0]]
        job["installed_tools"].remove(passed(WORKSPACE))
        report["platform_reports"]["units and corpus 1/2 (macos-latest)"] = {
            "job": 15, "installed_tools": [passed(WORKSPACE)]}
        ci_host_evidence.check_installed_tools(report)
        self.assertFalse(report["ok"])
        matrix = report["installed_tools"]
        self.assertEqual(matrix["Linux arm64"][WORKSPACE]["status"], "absent")
        self.assertEqual(matrix["Linux arm64"][WORKSPACE]["jobs"], [])
        self.assertEqual(matrix["macOS"][WORKSPACE]["status"], "duplicate")
        self.assertCountEqual(matrix["macOS"][WORKSPACE]["jobs"], [13, 15])
        for host in ("Linux arm64", "macOS"):
            self.assertTrue(any(host in issue and WORKSPACE in issue for issue in report["issues"]), report)


if __name__ == "__main__":
    unittest.main()

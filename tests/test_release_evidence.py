"""Offline batch 4 receipt checks against real Git trees."""
import hashlib
import json
from xml.etree import ElementTree as ET
import zipfile
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import check_release_evidence as evidence


def completed(**fields):
    return {"status": "completed", "conclusion": "success", **fields}


class ReleaseEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.repo = Path(temporary.name)

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Evidence", "-c", "user.email=evidence@example.test",
                 "-c", "commit.gpgsign=false", *args], cwd=cls.repo, text=True, stderr=subprocess.PIPE,
            ).strip()

        git("init")
        (cls.repo / "source").write_text("candidate\n")
        git("add", "source")
        git("commit", "-m", "nightly")
        cls.nightly = git("rev-parse", "HEAD")
        git("commit", "--allow-empty", "-m", "promotion")
        cls.promotion = git("rev-parse", "HEAD")
        (cls.repo / "source").write_text("different\n")
        git("commit", "-am", "another tree")
        cls.different = git("rev-parse", "HEAD")

    def setUp(self):
        runs = {name: str(i) for i, name in enumerate(sorted({w for w, _ in evidence.PR_REQUIRED}), 100)}
        self.pr = {
            "headRefOid": self.promotion,
            "statusCheckRollup": [
                completed(workflowName=workflow, name=job,
                          detailsUrl=f"https://github.com/example/crank/actions/runs/{runs[workflow]}/job/{job_id}")
                for job_id, (workflow, job) in enumerate(sorted(evidence.PR_REQUIRED), 900)
            ],
        }
        self.checkouts = dict.fromkeys(runs.values(), self.nightly)
        self.platforms = {
            host: completed(workflowName=f"platforms {host}", event="workflow_dispatch", headSha=self.promotion,
                            jobs=[completed(name=job, steps=[completed(name=step) for step in
                                                            sorted(evidence.platform_steps(host, job))])
                                  for job in sorted(jobs)])
            for host, jobs in evidence.PLATFORMS.items()
        }

    def check(self):
        return evidence.check(self.repo, self.nightly, self.pr, self.checkouts, self.platforms)

    def test_different_commit_ids_can_cover_the_same_tree(self):
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(len({record["tree"] for record in report["revisions"].values()}), 1)
        self.assertEqual({record["commit"] for record in report["revisions"].values()},
                         {self.nightly, self.promotion})

    def test_failed_cancelled_pending_and_skipped_checks_are_distinct(self):
        self.pr["statusCheckRollup"][0]["conclusion"] = "failure"
        self.platforms["Windows"]["status"] = "queued"
        self.platforms["Windows"]["jobs"][0]["conclusion"] = "cancelled"
        self.platforms["macOS"]["jobs"][0]["conclusion"] = "skipped"
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertTrue({"failure", "queued", "cancelled", "skipped"} <=
                        {issue.rsplit(": ", 1)[-1] for issue in report["issues"]})

    def test_mismatched_checked_out_tree_fails_even_with_green_jobs(self):
        self.pr["headRefOid"] = self.different
        self.checkouts["100"] = self.different
        self.platforms["Windows"]["headSha"] = self.different
        self.platforms["macOS"]["headSha"] = self.different
        report = self.check()
        self.assertFalse(report["ok"])
        self.assertEqual(sum("differs from nightly tree" in issue for issue in report["issues"]), 4)

    def test_green_rollup_with_missing_jobs_or_checkout_is_incomplete(self):
        self.pr["statusCheckRollup"].pop()
        self.checkouts.pop("100")
        self.platforms["Windows"]["jobs"] = [completed(name="focused (windows-latest)")]
        self.platforms["Windows"]["event"] = "pull_request"
        self.platforms["macOS"]["jobs"].append(self.platforms["macOS"]["jobs"][0])
        report = self.check()
        self.assertFalse(report["ok"])
        issues = "\n".join(report["issues"])
        self.assertIn("PR: missing required", issues)
        self.assertIn("PR run 100 checkout: missing or invalid commit ID", issues)
        self.assertIn("Windows full run: expected a dispatch or scheduled full run", issues)
        self.assertIn("Windows full run: missing required units 0/4 (windows-latest)", issues)
        self.assertIn("macOS full run: duplicate units and corpus", issues)

    def test_conclusion_in_status_field_does_not_count_as_completed(self):
        self.platforms["Windows"]["jobs"][0]["steps"][0]["status"] = "success"
        self.assertIn("invalid status success", "\n".join(self.check()["issues"]))

    def test_green_summaries_do_not_cover_missing_or_skipped_linux_jobs(self):
        missing = {"units (x64 shards 3 7 11) / phase", "corpus (arm64 shards 1 3) / phase",
                   "Wasmtime (x64) / phase", "tools (arm64) / tool versions", "kernel K0 checks (x64)"}
        checks = self.pr["statusCheckRollup"]
        checks[:] = [row for row in checks if row["name"] not in missing]
        for row in checks:
            if row["name"] == "kernel check cache (x64)":
                row["conclusion"] = "SKIPPED"
        report = self.check()
        for job in missing:
            self.assertIn(f"PR: missing required compiler correctness / {job}", report["issues"])
        self.assertIn("PR: compiler correctness / kernel check cache (x64): skipped", report["issues"])
        self.assertFalse(report["optional_skips"])

    def test_platform_steps_must_cover_the_assigned_work_even_on_green_jobs(self):
        cases = [
            ("Windows", "units 0/4", "Node worker directory grants"),
            ("Windows", "units 3/4", "Unit tests"),
            ("Windows", "corpus", "crank test over the pass corpus"),
            ("macOS", "units and corpus 0/2", "Build and load the Node directory adapter"),
            ("macOS", "units and corpus 1/2", "crank test over the pass corpus"),
            ("macOS", "units and corpus 1/2", "Unit tests"),
            ("macOS", "units and corpus 1/2", "Show the tools"),
        ]
        for host, prefix, step in cases:
            job = next(row for row in self.platforms[host]["jobs"] if row["name"].startswith(prefix))
            entry = next(row for row in job["steps"] if row["name"] == step)
            entry["conclusion"] = "skipped"
        report = self.check()
        self.assertEqual(len(report["issues"]), len(cases))
        for host, prefix, step in cases:
            self.assertTrue(any(f"{host} full run: {prefix}" in issue and issue.endswith(f"{step}: skipped")
                                for issue in report["issues"]))

    def test_missing_and_duplicate_steps_fail_but_unassigned_skips_are_normal(self):
        corpus = next(job for job in self.platforms["Windows"]["jobs"] if job["name"].startswith("corpus"))
        corpus["steps"].append(completed(name="Unit tests", conclusion="skipped"))
        self.assertTrue(self.check()["ok"])
        corpus["steps"] = [completed(name="Show the tools")] * 2
        report = self.check()
        self.assertTrue(any("duplicate Show the tools" in issue for issue in report["issues"]))
        self.assertTrue(any("missing required Keep the report" in issue for issue in report["issues"]))

    def test_cli_records_optional_skips_and_returns_nonzero_for_absent_input(self):
        self.pr["statusCheckRollup"].append({
            "status": "COMPLETED", "conclusion": "SKIPPED", "workflowName": "compiler correctness",
            "name": "optional test",
        })
        checkout = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            files = [Path(temporary) / f"{stem}.json" for stem in ("pr", "checkouts", "windows", "macos")]
            for path, data in zip(files, (self.pr, self.checkouts, *self.platforms.values()), strict=True):
                path.write_text(json.dumps(data))
            command = [sys.executable, checkout / "scripts/check_release_evidence.py", "--repo", self.repo,
                       "--nightly", self.nightly, "--pr", files[0], "--pr-checkouts", files[1],
                       "--windows", files[2], "--macos", files[3], "--jobs-only"]
            run = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stderr or run.stdout)
            self.assertEqual(json.loads(run.stdout)["optional_skips"], ["PR: compiler correctness / optional test"])
            files[3].unlink()
            run = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 1, run.stderr or run.stdout)
            self.assertFalse(json.loads(run.stdout)["ok"])

    def reports(self, *, omit=None, skipped=None, duplicate=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        for run_id, (host, run) in enumerate(self.platforms.items(), 1):
            run["databaseId"] = run_id
            for index, job in enumerate(run["jobs"]):
                job_id = job["databaseId"] = run_id * 100 + index
                artifact = job_id + 1000
                corpus = job["name"].startswith("corpus")
                shard = 0 if corpus else int(job["name"].split("/")[0][-1])
                prefix = (f"macos-{shard}" if host == "macOS" else
                          "corpus-0-windows" if corpus else f"units-{shard}-windows")
                archive = directory / f"{artifact}.zip"
                with zipfile.ZipFile(archive, "w") as report:
                    if not corpus:
                        root = ET.Element("testsuites")
                        suite = ET.SubElement(root, "testsuite", errors="0", failures="0")
                        cases = ["tests.optional.host_test"]
                        if shard == 0:
                            cases.extend(sorted(evidence.TEAM_CASES - {omit}))
                            if duplicate:
                                cases.append(duplicate)
                        for case in cases:
                            cls, name = case.rsplit(".", 1)
                            node = ET.SubElement(suite, "testcase", classname=cls, name=name)
                            if case in (skipped, "tests.optional.host_test"):
                                ET.SubElement(node, "skipped", message="no host")
                        suite.set("tests", str(len(cases) + 2))  # includes passing subtests
                        suite.set("skipped", str(len(suite.findall("testcase/skipped"))))
                        report.writestr("junit.xml", ET.tostring(root))
                    if corpus or host == "macOS":
                        backends = ("all", "direct-wasm") if host == "macOS" else ("interpreter", "native", "wasm", "direct-wasm")
                        path = "other" if shard else "work-team-results"
                        lines = [f"ok   tests/pass/{path}.crk [{b}] 0.1 s" for b in backends]
                        lines.append(f"{len(lines)} of {len(lines)} runs passed; 0 file runs skipped by named backend gaps")
                        report.writestr("corpus.log", "\n".join(lines))
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                (directory / f"{job_id}.log").write_text(
                    f"{self.promotion}\nHomebrew clang version 23.1.7\nLLD 23.1.7\nv24.11.1\nPython 3.14.0\n"
                    f"SHA256 digest of uploaded artifact zip is {digest}\n"
                    f"Artifact platform-{prefix}-{run_id}-2.zip successfully finalized. Artifact ID {artifact}\n")
        return directory

    def audit(self, directory):
        report = self.check()
        evidence.check_reports(report, directory, self.platforms)
        return report

    def test_platform_reports_record_tool_versions_and_unrelated_skips(self):
        report = self.audit(self.reports())
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(report["platform_reports"]), 7)
        mac = report["platform_reports"]["units and corpus 0/2 (macos-latest)"]
        self.assertEqual(mac["tools"]["clang"], "23.1.7")
        self.assertEqual(mac["skips"], [{"test": "tests.optional.host_test", "reason": "no host"}])

    def test_required_f23_test_must_pass_once_on_each_host(self):
        case = sorted(evidence.TEAM_CASES)[0]
        for failure in ("omit", "skipped", "duplicate"):
            with self.subTest(failure):
                report = self.audit(self.reports(**{failure: case}))
                self.assertFalse(report["ok"])
                self.assertIn(case, str(report["issues"]))

    def test_stale_log_missing_version_and_replaced_archive_fail(self):
        directory = self.reports()
        log = directory / "100.log"
        saved = log.read_text()
        for old, new in ((self.promotion, self.nightly), ("v24.11.1", ""), ("windows-1-", "windows-4-")):
            with self.subTest(old):
                log.write_text(saved.replace(old, new))
                self.assertFalse(self.audit(directory)["ok"])
        log.write_text(saved)
        (directory / "1100.zip").write_bytes(b"other run")
        self.assertIn("ZIP digest differs", str(self.audit(directory)["issues"]))

    def test_linux_receipt_is_bound_to_shard_and_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            archive = directory / "123.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("ci/environment.json", json.dumps({
                    "machine": "aarch64", "commit": self.promotion, "git_status": "", "python": "3.14",
                    "tools": {name: {"version": "1.0"} for name in ("clang", "node", "wasm-ld")}}))
                bundle.writestr("ci/units-shard-1.json", json.dumps({
                    "shard_index": 1, "unit_inventory": {"outcomes": [], "fixture_events": []}}))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            (directory / "55.log").write_text(
                f"{self.promotion}\nSHA256 digest of uploaded artifact zip is {digest}\n"
                "Artifact correctness-units-job-1-arm64-99-2.zip successfully finalized. Artifact ID 123\n")
            row = {"detailsUrl": "https://github.com/example/crank/actions/runs/99/job/55"}

            def audit(stems):
                return evidence.linux_job(directory, directory, row, {"99": self.promotion},
                                          "units-job-1-arm64", stems, "aarch64", evidence.Counter())

            context, entry = audit(["units-shard-1"])
            self.assertEqual(context, (self.promotion, "99", "2"))
            self.assertEqual(entry["sha256"], digest)
            with self.assertRaisesRegex(ValueError, "wrong Linux shard receipts"):
                audit(["units-shard-1", "units-shard-5"])
            archive.write_bytes(b"other run")
            with self.assertRaisesRegex(ValueError, "digest differs"):
                audit(["units-shard-1"])

    def test_linux_required_case_rejects_skipped_subtest(self):
        test = sorted(evidence.TEAM_CASES)[0].removeprefix("tests.")
        item = {"id": test, "outcome": "ok", "subtests": [
            {"id": test + " (backend='direct')", "outcome": "skipped", "reason": "missing tool"}]}
        inventory = {"outcomes": [item], "fixture_events": []}
        with self.assertRaisesRegex(ValueError, "required test or subtest"):
            evidence.linux_units(inventory, evidence.Counter(), [])
        skips = []
        item["id"] = "optional"
        evidence.linux_units(inventory, evidence.Counter(), skips)
        self.assertEqual(skips[0]["reason"], "missing tool")

    def test_review_binds_all_exclusions_and_reasons_to_one_tree(self):
        def audit(review=None):
            report = {"issues": [], "revisions": {"nightly": {"tree": "candidate"}},
                      "linux_reports": {"units": {"skips": [{"test": "linux", "reason": "no tool"}]}},
                      "platform_reports": {"win": {"skips": [{"test": "win", "reason": "no host"}]}}}
            evidence.check_skip_review(report, review)
            return report

        first = audit()
        self.assertFalse(first["ok"])
        review = first["skip_review"]
        self.assertFalse(audit(review)["ok"])
        for row in review["exclusions"]:
            row["justification"] = "covered on the other host"
        self.assertTrue(audit(review)["ok"])
        self.assertFalse(audit({**review, "tree": "other"})["ok"])
        self.assertFalse(audit({**review, "exclusions": review["exclusions"][:1]})["ok"])
        review["exclusions"][0]["reason"] = "different skip"
        self.assertFalse(audit(review)["ok"])

    def test_green_linux_jobs_without_artifacts_cannot_pass(self):
        report = self.check()
        self.assertTrue(report["ok"])
        with tempfile.TemporaryDirectory() as tmp:
            evidence.check_linux(report, Path(tmp), self.pr, self.checkouts)
        self.assertFalse(report["ok"])
        self.assertEqual(report["linux_reports"], {})
        for job in ("Wasmtime (arm64)", "units (x64 shards 0 4 8)", "corpus (arm64 shards 1 3)"):
            self.assertIn(job, str(report["issues"]))

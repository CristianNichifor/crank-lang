"""Offline batch 4 receipt checks against real Git trees."""
import hashlib
import io
import json
from xml.etree import ElementTree as ET
import zipfile
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import check_release_evidence as evidence, ci_host_evidence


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
        def fixtures(index, total):
            names = ("work-team-results", "other")
            return [evidence.ci_platform_corpus.ROOT / "tests/pass" / (name + ".crk")
                    for name in names[index::total]]

        mock = patch.object(evidence.ci_platform_corpus, "files_with_tests", side_effect=fixtures)
        mock.start()
        self.addCleanup(mock.stop)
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

    def manual_runs(self):
        for run in self.platforms.values():
            run["headBranch"] = "dev"
        return completed(workflowName="compiler correctness", event="workflow_dispatch",
                         headSha=self.promotion, headBranch="dev",
                         jobs=[completed(name=row["name"], steps=[
                             completed(name="Run correctness phase"),
                             completed(name="Preserve correctness evidence")])
                             for row in self.pr["statusCheckRollup"]
                             if row["workflowName"] == "compiler correctness"])

    def test_host_refresh_outputs_one_json_document_even_with_aggregator_notices(self):
        def collect(_):
            print("::notice title=Unit test times are stale::refresh timings")
            return {"ok": True, "issues": []}

        argv = ["ci_host_evidence", "--linux", "1", "--macos", "2", "--windows", "3"]
        with (patch.object(sys, "argv", argv), patch.object(subprocess, "check_output", return_value=b"{}"),
              patch.object(ci_host_evidence, "collect", collect), patch.object(sys, "stdout", io.StringIO()) as out,
              patch.object(sys, "stderr", io.StringIO()) as err):
            self.assertEqual(ci_host_evidence.main(), 0)
        self.assertEqual(json.loads(out.getvalue()), {"ok": True, "issues": []})
        self.assertIn("::notice", err.getvalue())

    def test_host_refresh_requires_exact_manual_dev_revision_even_for_equal_trees(self):
        linux = self.manual_runs()
        self.assertEqual(ci_host_evidence.validate_runs(self.promotion, linux, self.platforms), [])
        for field, value in (("headSha", self.nightly), ("event", "pull_request"), ("headBranch", "main")):
            with self.subTest(field=field), patch.dict(self.platforms["Windows"], {field: value}):
                with self.assertRaisesRegex(ValueError, "Windows: expected a manual dev run"):
                    ci_host_evidence.validate_runs(self.promotion, linux, self.platforms)

    def test_host_refresh_rejects_reuse_and_incomplete_full_runs(self):
        linux = self.manual_runs()
        phase = next(job for job in linux["jobs"] if job["name"].endswith(" / phase"))
        phase["steps"][0]["conclusion"] = "skipped"
        self.platforms["macOS"]["jobs"].pop()
        self.platforms["Windows"]["jobs"] = [completed(name="focused (windows-latest)")]
        with self.assertRaises(ValueError) as error:
            ci_host_evidence.validate_runs(self.promotion, linux, self.platforms)
        for expected in ("missing fresh results", "macOS full run: missing required", "Windows full run: missing required"):
            self.assertIn(expected, str(error.exception))

    def test_different_commit_ids_can_cover_the_same_tree(self):
        report = self.check()
        self.assertTrue(report["ok"], report)
        self.assertEqual(len({record["tree"] for record in report["revisions"].values()}), 1)
        self.assertEqual({record["commit"] for record in report["revisions"].values()},
                         {self.nightly, self.promotion})

    def test_discovery_checkout_must_be_clean_and_match_the_candidate(self):
        report = self.check()
        evidence.check_checkout(report, self.repo)
        self.assertIn("local verifier checkout differs from nightly tree", report["issues"])
        report = self.check()
        report["revisions"]["nightly"]["tree"] = evidence.git_oid(self.repo, "HEAD^{tree}")
        evidence.check_checkout(report, self.repo)
        self.assertTrue(report["ok"], report)
        with tempfile.NamedTemporaryFile(dir=self.repo):
            evidence.check_checkout(report, self.repo)
        self.assertIn("local verifier checkout is dirty", report["issues"])

    def test_windows_arm_probe_needs_the_checked_out_commit_and_one_live_pass(self):
        row = next(r for r in self.pr["statusCheckRollup"] if r["workflowName"] == "Windows ARM64 native teams")
        job = row["detailsUrl"].rsplit("/", 1)[1]
        name = "test_scoped_jobs_drain_cancel_and_retire_partial_startup"
        case = f"test_windows_native_team.WindowsNativeTeam.{name}"
        line = f"2026-01-01T00:00:00Z {name} ({case}) ... ok\n"
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def audit():
                report = self.check()
                evidence.check_arm_probe(report, directory, self.pr, self.checkouts)
                return report

            self.assertFalse(audit()["ok"])
            log = directory / f"{job}.log"
            for commit, output in ((self.promotion, line), (self.nightly, line * 2),
                                   (self.nightly, line.replace("... ok", "... skipped 'no SDK'")),
                                   (self.nightly, "OK\n")):
                log.write_text(commit + "\n" + output)
                self.assertFalse(audit()["ok"])
            log.write_text(self.nightly + "\n" + line)
            self.assertEqual(audit()["windows_arm64"], {"job": job, "commit": self.nightly, "test": case})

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
        missing = {evidence.shard_jobs("x64")["units", 3][0], evidence.shard_jobs("arm64")["corpus", 1][0],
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
                            required = evidence.WINDOWS_REQUIRED if host == "Windows" else evidence.TEAM_CASES
                            cases.extend(sorted(required - {omit}))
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
                        paths = ("work-team-results", "other")
                        if host == "macOS":
                            paths = paths[shard::2]
                        lines = [f"ok   tests/pass/{path}.crk [{b}] 0.1 s" for path in paths for b in backends]
                        lines.append(f"{len(lines)} of {len(lines)} runs passed; 0 file runs skipped by named backend gaps")
                        report.writestr("corpus.log", "\n".join(lines))
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                addon = ""
                if host == "Windows" and job["name"].startswith("units 0/"):
                    addon = "".join(f"PASS Windows Node directory adapter {probe}\n"
                                    for probe in evidence.ADDON_PROBES)
                (directory / f"{job_id}.log").write_text(
                    addon +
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

    def test_platform_subtest_skips_are_separate_exclusions(self):
        suite = ET.Element("testsuite", errors="0", failures="0", tests="6", skipped="4")
        root = ET.Element("testsuites")
        root.append(suite)
        case = ET.SubElement(suite, "testcase", classname="tests.optional", name="host_test")
        for _ in range(4):
            ET.SubElement(case, "skipped", message="no host")
        skips = []
        self.assertEqual(evidence.junit(ET.tostring(root), {}, skips, set()), 1)
        self.assertEqual(skips, [{"test": "tests.optional.host_test", "reason": "no host"}] * 4)
        with self.assertRaisesRegex(ValueError, "required test skipped"):
            evidence.junit(ET.tostring(root), {}, [], {"tests.optional.host_test"})
        for attr, count in (("skipped", "1"), ("skipped", "5"), ("tests", "3")):
            with self.subTest(attr=attr, count=count), patch.dict(suite.attrib, {attr: count}):
                with self.assertRaisesRegex(ValueError, "count"):
                    evidence.junit(ET.tostring(root), {}, [], set())
        for tag in ("failure", "error", "unknown", "skipped"):
            case[-1].tag = tag
            case[-1].set("message", " " if tag == "skipped" else "unexpected result")
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                evidence.junit(ET.tostring(root), {}, [], set())

    def test_required_f23_test_must_pass_once_on_each_host(self):
        case = sorted(evidence.TEAM_CASES)[0]
        for failure in ("omit", "skipped", "duplicate"):
            with self.subTest(failure):
                report = self.audit(self.reports(**{failure: case}))
                self.assertFalse(report["ok"])
                self.assertIn(case, str(report["issues"]))

    def test_windows_io_and_wasm_exports_need_actual_passing_cases(self):
        for case in sorted(evidence.WINDOWS_REQUIRED - evidence.TEAM_CASES):
            for failure in ("omit", "skipped", "duplicate"):
                with self.subTest(case=case, failure=failure):
                    report = self.audit(self.reports(**{failure: case}))
                    self.assertFalse(report["ok"])
                    self.assertIn(case, str(report["issues"]))

    def test_windows_directory_step_must_run_each_adapter_probe_once(self):
        directory = self.reports()
        job = next(j for j in self.platforms["Windows"]["jobs"] if j["name"].startswith("units 0/"))
        log = directory / f"{job['databaseId']}.log"
        original = log.read_text()
        line = f"PASS Windows Node directory adapter {evidence.ADDON_PROBES[0]}\n"
        for changed in (original.replace(line, ""), original + line):
            log.write_text(changed)
            report = self.audit(directory)
            self.assertFalse(report["ok"])
            self.assertIn("directory adapter evidence", str(report["issues"]))

    def test_incomplete_platform_corpus_fails_even_with_matching_totals(self):
        directory = self.reports()
        extra = evidence.ci_platform_corpus.ROOT / "tests/pass/missing.crk"
        with patch.object(evidence.ci_platform_corpus, "files_with_tests", return_value=[extra]):
            report = self.audit(directory)
        self.assertFalse(report["ok"])
        self.assertIn("wrong platform corpus inventory", str(report["issues"]))

    def test_costs_are_bound_to_the_candidate_tree(self):
        report = self.check()
        evidence.check_costs(report, None, self.repo)
        self.assertFalse(report["ok"])
        with tempfile.TemporaryDirectory() as folder:
            costs = Path(folder) / "costs.json"
            costs.write_text("{}")
            report = self.check()
            with patch("scripts.check_team_costs.team_costs", return_value={"passed": True}) as validate:
                evidence.check_costs(report, costs, self.repo)
            validate.assert_called_once_with({}, report["revisions"]["nightly"]["tree"], root=self.repo)
            self.assertTrue(report["ok"])
            self.assertEqual(report["team_costs"], {"passed": True})
            with patch("scripts.check_team_costs.team_costs", side_effect=ValueError("wrong tree")):
                evidence.check_costs(report, costs, self.repo)
            self.assertFalse(report["ok"])
            self.assertIn("wrong tree", str(report["issues"]))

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

    def test_linux_architectures_must_use_one_run_attempt(self):
        def validated_job(directory, target, row, checkouts, prefix, stems, machine, cases):
            if prefix.startswith("units-job-0-"):
                cases.update(evidence.LINUX_REQUIRED)
            return (self.nightly, "101", "1" if machine == "x86_64" else "2"), {}

        with patch.object(evidence, "linux_job", side_effect=validated_job), \
                patch("scripts.ci_aggregate.validate"):
            report = self.check()
            evidence.check_linux(report, self.repo, self.pr, self.checkouts)
        self.assertEqual(report["issues"], ["Linux architectures used different checkouts, runs or attempts"])

    def test_green_linux_jobs_without_artifacts_cannot_pass(self):
        report = self.check()
        self.assertTrue(report["ok"])
        with tempfile.TemporaryDirectory() as tmp:
            evidence.check_linux(report, Path(tmp), self.pr, self.checkouts)
        self.assertFalse(report["ok"])
        self.assertEqual(report["linux_reports"], {})
        for job in ("Wasmtime (arm64)", evidence.shard_jobs("x64")["units", 0][0], evidence.shard_jobs("arm64")["corpus", 1][0]):
            self.assertIn(job, str(report["issues"]))

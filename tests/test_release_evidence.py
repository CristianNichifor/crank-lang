"""Offline batch 4 receipt checks against real Git trees."""
import json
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
        self.pr = {
            "headRefOid": self.promotion,
            "statusCheckRollup": [
                completed(workflowName=workflow, name=job,
                          detailsUrl=f"https://github.com/example/crank/actions/runs/{run}/job/900")
                for run, (workflow, job) in enumerate(sorted(evidence.PR_REQUIRED), 100)
            ],
        }
        self.checkouts = {str(run): self.nightly for run in range(100, 100 + len(evidence.PR_REQUIRED))}
        self.platforms = {
            host: completed(workflowName=f"platforms {host}", event="workflow_dispatch", headSha=self.promotion,
                            jobs=[completed(name=job) for job in sorted(jobs)])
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
                       "--windows", files[2], "--macos", files[3]]
            run = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 0, run.stderr or run.stdout)
            self.assertEqual(json.loads(run.stdout)["optional_skips"], ["PR: compiler correctness / optional test"])
            files[3].unlink()
            run = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(run.returncode, 1, run.stderr or run.stdout)
            self.assertFalse(json.loads(run.stdout)["ok"])

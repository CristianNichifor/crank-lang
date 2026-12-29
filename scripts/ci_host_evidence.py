"""Collect three complete manual dev runs from GitHub Actions for the current checkout.

Use --discover to select the newest manual run per host at HEAD, even if it failed.
Job timing separates creation-to-start delay from execution. Both can be absent.
See docs/guides/ci.md. This verifies platform coverage only. It never dispatches jobs.
"""
import argparse
from contextlib import redirect_stdout
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from scripts import check_release_evidence as evidence

LINUX = "compiler correctness"
FIELDS = "databaseId,workflowName,event,headBranch,headSha,status,conclusion,jobs,url"
WORKFLOWS = {"Linux": LINUX, **{host: f"platforms {host}" for host in evidence.PLATFORMS}}


def discover(commit):
    """Select by revision and recency only. Never fall back to an older passing run."""
    rows = json.loads(subprocess.check_output([
        "gh", "run", "list", "--commit", commit, "--branch", "dev", "--event", "workflow_dispatch",
        "--limit", "100", "--json", "databaseId,workflowName,event,headBranch,headSha,createdAt",
    ], cwd=ROOT))
    latest = {}
    for row in rows:
        if (row["event"], row["headBranch"], row["headSha"]) != ("workflow_dispatch", "dev", commit):
            continue
        key = row["workflowName"]
        latest[key] = max(latest.get(key, ("", 0)), (row["createdAt"], row["databaseId"]))
    missing = [host for host, workflow in WORKFLOWS.items() if workflow not in latest]
    if missing:
        raise ValueError(f"No manual dev run found at {commit} for {', '.join(missing)}")
    return {host: latest[workflow][1] for host, workflow in WORKFLOWS.items()}


def elapsed(start, end):
    if start and end:
        seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
        if seconds >= 0:
            return seconds
    return None


def job_timings(run):
    """Match the run view by job ID, including partial reruns. Never infer a start from a cancellation."""
    # The CLI run view omits job creation time. One jobs page covers each current matrix.
    rows = json.loads(subprocess.check_output([
        "gh", "api", "repos/{owner}/{repo}/actions/runs/" + str(run["databaseId"]) + "/jobs?per_page=100",
    ], cwd=ROOT))["jobs"]
    jobs = {row["id"]: row for row in rows}
    result = []
    for job in run["jobs"]:
        row = jobs.get(job["databaseId"], {})
        started = row.get("started_at") if row.get("steps") else None
        result.append({"job": job["databaseId"], "name": job["name"], "status": evidence.status(job),
                       "queue_seconds": elapsed(row.get("created_at"), started),
                       "execution_seconds": elapsed(started, row.get("completed_at"))})
    return result


def validate_runs(commit, linux, platforms):
    issues, skipped = [], []
    for host, run in {"Linux": linux, **platforms}.items():
        if (run["event"], run["headBranch"], run["headSha"]) != ("workflow_dispatch", "dev", commit):
            issues.append(f"{host}: expected a manual dev run at {commit}")
    for host in evidence.PLATFORMS:
        evidence.check_platform_jobs(host, platforms[host], issues, skipped)
    if linux["workflowName"] != LINUX or evidence.status(linux) != "success":
        issues.append("Linux: expected a successful compiler correctness run")
    required = {name for workflow, name in evidence.PR_REQUIRED if workflow == LINUX}
    evidence.check_jobs([(job["name"], job) for job in linux["jobs"]], required, "Linux", issues, skipped)
    for job in linux["jobs"]:
        if job["name"].endswith(" / phase"):
            steps = {step["name"] for step in job["steps"] if evidence.status(step) == "success"}
            if not {"Run correctness phase", "Preserve correctness evidence"} <= steps:
                issues.append(f'Linux: missing fresh results from {job["name"]}')
    if issues:
        raise ValueError("\n".join(issues))
    return skipped


def download(directory, job):
    def fetch(resource, path):
        with path.open("xb") as output:
            subprocess.run(["gh", "api", "--allow-escape-sequences",
                            "repos/{owner}/{repo}/actions/" + resource],
                           cwd=ROOT, stdout=output, check=True)

    fetch(f"jobs/{job}/logs", directory / f"{job}.log")
    artifact = evidence.one(r"successfully finalized\. Artifact ID ([1-9]\d*)$",
                            evidence.job_log(directory, job), "artifact upload")
    fetch(f"artifacts/{artifact}/zip", directory / f"{artifact}.zip")


def check_installed_tools(report):
    """Distinguish a documented exclusion from a missing result on each host."""
    summary = report["installed_tools"] = {}
    groups = {}
    for arch in evidence.SHARD_JOBS:
        groups[f"Linux {arch}"] = [report["linux_reports"][name]
                                  for (phase, _), (name, _) in evidence.shard_jobs(arch).items()
                                  if phase == "units" and name in report["linux_reports"]]
    for host, names in evidence.PLATFORMS.items():
        groups[host] = [report["platform_reports"][name] for name in sorted(names)
                        if name.startswith("units ") and name in report["platform_reports"]]
    for host, entries in groups.items():
        summary[host] = {}
        for test in evidence.INSTALLED_CASES:
            matches = [(int(entry["job"]), item) for entry in entries
                       for item in entry["installed_tools"] if item["test"] == test]
            if len(matches) == 1:
                status = matches[0][1]["status"]
            else:
                status = "duplicate" if matches else "absent"
                report["issues"].append(f"{host}: {status} installed tool result for {test}")
            summary[host][test] = {
                "status": status, "jobs": [job for job, _ in matches],
                "reasons": [reason for _, item in matches for reason in item["reasons"]],
            }
    report["ok"] = not report["issues"]
    # A recorded exclusion is a valid result, but cannot demonstrate coverage.
    report["installed_tools_complete"] = report["ok"] and all(
        item["status"] == "passed" for host in summary.values() for item in host.values()
    )


def collect(runs):
    commit = evidence.git_oid(ROOT, "HEAD")
    if not evidence.OID.fullmatch(commit):
        raise ValueError("cannot resolve checkout")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise ValueError("use a clean checkout and write the report outside the source tree")
    linux = runs["Linux"]
    platforms = {host: runs[host] for host in evidence.PLATFORMS}
    skipped = validate_runs(commit, linux, platforms)
    report = {"commit": commit, "tree": evidence.git_oid(ROOT, "HEAD^{tree}"),
              "runs": {host: run["url"] for host, run in runs.items()},
              "optional_skips": skipped, "issues": []}
    # Reuse the receipt and inventory checks with the manual run's actual job URLs.
    rollup = []
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        for job in linux["jobs"]:
            if job["name"].endswith(" / phase"):
                download(directory, job["databaseId"])
                rollup.append({"workflowName": LINUX, "name": job["name"], "detailsUrl": job["url"]})
        evidence.check_linux(report, directory, {"statusCheckRollup": rollup},
                             {str(linux["databaseId"]): commit})
        for host, run in platforms.items():
            for job in run["jobs"]:
                if job["name"] in evidence.PLATFORMS[host]:
                    download(directory, job["databaseId"])
        evidence.check_reports(report, directory, platforms)
    check_installed_tools(report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discover", action="store_true", help="find manual dev runs matching HEAD")
    for host in WORKFLOWS:
        parser.add_argument("--" + host.lower(), type=int)
    args = parser.parse_args()
    ids = {host: getattr(args, host.lower()) for host in WORKFLOWS}
    supplied = sum(value is not None for value in ids.values())
    if supplied != (0 if args.discover else len(ids)):
        parser.error("use --discover or give all three run IDs")
    timings, timing_errors = {}, {}
    try:
        if args.discover:
            ids = discover(evidence.git_oid(ROOT, "HEAD"))
        runs = {host: json.loads(subprocess.check_output(
            ["gh", "run", "view", str(ids[host]), "--json", FIELDS], cwd=ROOT))
                for host in WORKFLOWS}
        for host, run in runs.items():
            if "jobs" not in run:
                continue
            try:
                timings[host] = job_timings(run)
            except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
                # Timing is supplementary. Missing telemetry cannot replace or prevent receipt checks.
                timing_errors[host] = str(error)
        # The CI aggregator prints shard balancing notices during validation.
        # Keep stdout a single report even when the timing inventory is stale.
        with redirect_stdout(sys.stderr):
            report = collect(runs)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        report = {"ok": False, "issues": [str(error)]}
    if timings:
        report["job_timings"] = timings
    if timing_errors:
        report["timing_errors"] = timing_errors
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

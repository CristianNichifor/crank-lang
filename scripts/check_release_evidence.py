#!/usr/bin/env python3
"""Check the batch 4 CI evidence for one Git tree, using saved GitHub CLI JSON.

See docs/design/full-language.md for capture commands and what this check covers.
"""
import argparse
from collections import Counter
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
from xml.etree import ElementTree as ET
import zipfile


PR_REQUIRED = {
    ("format", "crank fmt --check"),
    ("compiler correctness", "detect docs-only change"),
    ("compiler correctness", "code changes"),
    ("compiler correctness", "reuse tested inputs"),
    ("compiler correctness", "kernel K0 checks (x64)"),
    ("compiler correctness", "kernel check cache (x64)"),
    ("benchmark cachegrind", "tools (x64) / tool versions"),
    ("benchmark cachegrind", "reuse tested inputs"),
    ("platforms Windows", "focused (windows-latest)"),
    ("Windows ARM64 native teams", "Scoped worker runtime (windows-11-arm)"),
    ("benchmark changes", "compiler throughput (x64)"),
    ("benchmark changes", "benchmark changed paths (x64)"),
    ("benchmark cachegrind", "cachegrind and paired timing (x64)"),
}
# Aggregate correctness jobs can pass without running every phase. Require
# the individual jobs as well, even when validating a saved partial rollup.
for arch in ("x64", "arm64"):
    PR_REQUIRED.update(("compiler correctness", job) for job in (
        f"correctness ({arch})",
        f"tools ({arch}) / tool versions",
        f"Wasmtime ({arch}) / phase",
        *(f"units ({arch} shards {i} {i+4} {i+8}) / phase" for i in range(4)),
        *(f"corpus ({arch} shards {i} {i+2}) / phase" for i in range(2)),
    ))

PLATFORMS = {
    "Windows": {"corpus (windows-latest)", *(f"units {index}/4 (windows-latest)" for index in range(4))},
    "macOS": {f"units and corpus {index}/2 (macos-latest)" for index in range(2)},
}
OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
JOB_URL = re.compile(r"https://github\.com/[^/]+/[^/]+/actions/runs/([1-9][0-9]*)/job/[1-9][0-9]*")


def platform_steps(platform, name):
    # The Windows workflow includes steps for all parts of its matrix.
    # Only the assigned part should run, while macOS runs both on each shard.
    required = {"Show the tools", "Keep the report"}
    if platform == "macOS":
        required.update({"Build and load the Node directory adapter", "Unit tests", "crank test over the pass corpus"})
    elif name.startswith("corpus "):
        required.add("crank test over the pass corpus")
    else:
        required.add("Unit tests")
        if name.startswith("units 0/"):
            required.add("Node worker directory grants")
    return required


def rows(value, label, issues):
    if not isinstance(value, list) or not value:
        issues.append(f"{label}: missing or empty")
        return []
    if any(not isinstance(row, dict) for row in value):
        issues.append(f"{label}: expected objects")
    return [row for row in value if isinstance(row, dict)]


def status(row):
    state = str(row.get("status", "")).lower()
    conclusion = str(row.get("conclusion") or "").lower()
    if state == "completed":
        return conclusion or "missing conclusion"
    return f"invalid status {state}" if state in {"success", "skipped"} else state or "missing status"


def check_jobs(jobs, required, label, issues, optional_skips):
    counts = Counter(name for name, _ in jobs)
    for name in sorted(required - counts.keys()):
        issues.append(f"{label}: missing required {name}")
    for name, row in jobs:
        if counts[name] > 1:
            issues.append(f"{label}: duplicate {name}")
            counts[name] = 0
        result = status(row)
        if result == "skipped" and name not in required:
            optional_skips.append(f"{label}: {name}")
        elif result != "success":
            issues.append(f"{label}: {name}: {result}")


def git_oid(repo, spec):
    return subprocess.run(
        ["git", "--no-replace-objects", "rev-parse", "--verify", "--end-of-options", spec], cwd=repo,
        capture_output=True, text=True, timeout=10,
    ).stdout.strip()


def check(repo, nightly, pr, pr_checkouts, platforms):
    issues, optional_skips, revisions = [], [], {}

    def record(label, revision, *, ref=False):
        if not isinstance(revision, str) or not (ref or OID.fullmatch(revision)):
            issues.append(f"{label}: missing or invalid commit ID")
            return
        commit = git_oid(repo, f"{revision}^{{commit}}")
        if not OID.fullmatch(commit) or (not ref and commit != revision):
            issues.append(f"{label}: commit {revision} is unavailable in the local repository")
            return
        tree = git_oid(repo, f"{commit}^{{tree}}")
        if not OID.fullmatch(tree):
            issues.append(f"{label}: cannot resolve tree for {commit}")
            return
        revisions[label] = {"commit": commit, "tree": tree}
        expected = revisions.get("nightly")
        if expected and tree != expected["tree"]:
            issues.append(f"{label}: tree {tree} differs from nightly tree {expected['tree']}")

    record("nightly", nightly, ref=True)
    record("PR head", pr.get("headRefOid"))
    checks = rows(pr.get("statusCheckRollup"), "PR checks", issues)
    required = {f"{workflow} / {job}" for workflow, job in PR_REQUIRED}
    check_jobs([(f"{row.get('workflowName')} / {row.get('name')}", row) for row in checks],
               required, "PR", issues, optional_skips)
    run_ids = set()
    for row in checks:
        # A skipped check has no checkout to verify. Its result has already
        # been checked against the policy for required jobs.
        if status(row) != "success":
            continue
        match = JOB_URL.fullmatch(str(row.get("detailsUrl", "")))
        if not match:
            issues.append(f"PR: {row.get('name')}: missing GitHub Actions job URL")
            continue
        run_ids.add(match[1])
    for run_id in sorted(run_ids):
        record(f"PR run {run_id} checkout", pr_checkouts.get(run_id))

    for platform, expected in PLATFORMS.items():
        run = platforms[platform]
        label = f"{platform} full run"
        record(label, run.get("headSha"))
        if run.get("workflowName") != f"platforms {platform}":
            issues.append(f"{label}: wrong or missing workflow name")
        if run.get("event") not in {"workflow_dispatch", "schedule"}:
            issues.append(f"{label}: expected a dispatch or scheduled full run")
        if status(run) != "success":
            issues.append(f"{label}: {status(run)}")
        jobs = rows(run.get("jobs"), f"{label} jobs", issues)
        check_jobs([(str(row.get("name") or "<unnamed>"), row) for row in jobs],
                   expected, label, issues, optional_skips)
        for job in jobs:
            name = str(job.get("name"))
            if name not in expected or status(job) != "success":
                continue
            step_label = f"{label}: {name} steps"
            steps = rows(job.get("steps"), step_label, issues)
            required_steps = platform_steps(platform, name)
            check_jobs([(step["name"], step) for step in steps if str(step.get("name")) in required_steps],
                       required_steps, step_label, issues, optional_skips)

    return {"ok": not issues, "revisions": revisions, "issues": issues, "optional_skips": optional_skips}


# Pin the evidence by test identity so a deleted or skipped test cannot
# disappear behind a successful matrix job. Additional skips need review.
TEAM_CASES = {
    "tests.test_work_batch.WorkBatchTests." + name for name in (
        "test_clang_batches", "test_direct_batches",
        "test_native_batch_uses_one_group_for_each_dynamic_range",
        "test_native_pool_participates_drains_and_reuses_or_falls_back",
        "test_unused_team_has_no_native_startup_or_heap_calls",
        "test_unused_team_preserves_clang_wasm_core_sections",
        "test_unused_team_preserves_direct_wasm_core_sections",
    )
} | {"tests.test_wasm_workers_cli.WasmWorkersCliTests.test_scoped_team_reuse_shutdown_and_host_refusal"}


def one(pattern, text, label):
    matches = re.findall(pattern, text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError(f"expected exactly one {label}, found {len(matches)}")
    return matches[0]


def junit(data, cases, skipped):
    root = ET.fromstring(data)
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError("expected one pytest suite")
    suite = root[0]
    tests = suite.findall("testcase")
    # Pytest totals include successful subtests which lack individual XML nodes.
    if not tests or int(suite.attrib["tests"]) < len(tests):
        raise ValueError("missing tests or incomplete JUnit count")
    if suite.get("errors") != "0" or suite.get("failures") != "0":
        raise ValueError("JUnit reported errors or failures")
    skip_count = 0
    for test in tests:
        name = f"{test.attrib['classname']}.{test.attrib['name']}"
        if len(test):
            if len(test) != 1 or test[0].tag != "skipped":
                raise ValueError(f"{name}: unsuccessful or unknown JUnit result")
            reason = test[0].get("message") or test[0].text
            if not reason or not reason.strip():
                raise ValueError(f"{name}: missing skip reason")
            skipped.append({"test": name, "reason": reason})
            skip_count += 1
        if name in TEAM_CASES:
            if len(test):
                raise ValueError(f"{name}: required test skipped")
            cases[name] += 1
    if suite.get("skipped") != str(skip_count):
        raise ValueError("incomplete JUnit skip count")
    return len(tests)


def platform_report(directory, platform, run, job, cases, engines):
    name = job["name"]
    job_id, run_id = job["databaseId"], run["databaseId"]
    if any(type(n) is not int or n <= 0 for n in (job_id, run_id)):
        raise ValueError("invalid job or run ID")
    # Use raw Actions job logs, without the prefixes added by gh run view.
    raw = (directory / f"{job_id}.log").read_text(encoding="utf-8-sig")
    log = re.sub(r"^\d{4}-\d\d-\d\dT[0-9:.]+Z ", "", raw, flags=re.MULTILINE)
    if run["headSha"] not in log.splitlines():
        raise ValueError("checkout commit absent from log")
    shard = name.split("/")[0].split()[-1]
    prefix = (f"macos-{shard}" if platform == "macOS" else
              "corpus-0-windows" if name.startswith("corpus ") else f"units-{shard}-windows")
    artifact = one(rf"^Artifact platform-{prefix}-{run_id}-[1-9]\d*\.zip successfully finalized\. Artifact ID ([1-9]\d*)$",
                   log, "matching shard upload")
    digest = one(r"^SHA256 digest of uploaded artifact zip is ([a-f0-9]{64})$", log, "upload digest")
    archive = (directory / f"{artifact}.zip").read_bytes()
    if hashlib.sha256(archive).hexdigest() != digest:
        raise ValueError("ZIP digest differs from upload")
    versions = {tool: one(rf"^{pattern}(\d+\.\d+\.\d+[^\n]*)$", log, tool)
                for tool, pattern in (("clang", "(?:Homebrew )?clang version "), ("wasm-ld", "(?:Homebrew )?LLD "),
                                      ("node", "v"), ("python", "Python "))}
    result = {"job": job_id, "artifact": artifact, "sha256": digest, "tools": versions, "skips": []}
    with zipfile.ZipFile(BytesIO(archive)) as report:
        if len(report.namelist()) != len(set(report.namelist())):
            raise ValueError("duplicate report member")
        if not name.startswith("corpus "):
            result["tests"] = junit(report.read("junit.xml"), cases, result["skips"])
        if platform == "macOS" or name.startswith("corpus "):
            corpus = report.read("corpus.log").decode("utf-8").replace("\r\n", "\n")
            count = one(r"^([1-9]\d*) of \1 runs passed; 0 file runs skipped by named backend gaps$",
                        corpus, "complete corpus summary")
            passed = re.findall(r"^ok +([^ ]+) \[([^\]]+)\] [\d.]+ s$", corpus, re.MULTILINE)
            if int(count) != len(passed) or len(set(passed)) != len(passed):
                raise ValueError("incomplete or duplicated corpus runs")
            engines.update(backend for path, backend in passed if path == "tests/pass/work-team-results.crk")
            result["corpus_runs"] = len(passed)
    return result


def check_reports(report, directory, platforms):
    issues = report["issues"]
    report["platform_reports"] = {}
    for platform, expected in PLATFORMS.items():
        run = platforms[platform]
        cases, engines = Counter(), Counter()
        for job in rows(run.get("jobs"), platform, issues):
            name = str(job.get("name"))
            if name not in expected:
                continue
            try:
                entry = platform_report(directory, platform, run, job, cases, engines)
                report["platform_reports"][name] = entry
            except (OSError, KeyError, TypeError, ValueError, ET.ParseError, zipfile.BadZipFile) as error:
                issues.append(f"{platform}: {name}: {error}")
        for test in sorted(TEAM_CASES):
            if cases[test] != 1:
                issues.append(f"{platform}: expected one passing {test}, found {cases[test]}")
        targets = ("all", "direct-wasm") if platform == "macOS" else ("interpreter", "native", "wasm", "direct-wasm")
        if engines != Counter(targets):
            issues.append(f"{platform}: missing or duplicate work-team-results backend coverage: {dict(engines)}")
    report["ok"] = not issues


def read_object(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository containing tested commits")
    parser.add_argument("--nightly", required=True, help="frozen nightly ref or commit")
    parser.add_argument("--pr", required=True, type=Path, help="saved gh pr view JSON")
    parser.add_argument("--pr-checkouts", required=True, type=Path, help="JSON object mapping PR run IDs to checked-out commit IDs")
    for option in ("windows", "macos"):
        parser.add_argument(f"--{option}", required=True, type=Path, help="saved gh run view JSON for the full matrix")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--reports", type=Path, help="directory with raw JOB.log files and ARTIFACT.zip downloads")
    mode.add_argument("--jobs-only", action="store_true", help="check only tree and job status, without test evidence")
    args = parser.parse_args(argv)
    try:
        platforms = {"Windows": read_object(args.windows), "macOS": read_object(args.macos)}
        report = check(args.repo, args.nightly, read_object(args.pr), read_object(args.pr_checkouts),
                       platforms)
        if args.reports:
            check_reports(report, args.reports, platforms)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        report = {"ok": False, "revisions": {}, "issues": [str(error)], "optional_skips": []}
    report["scope"] = "jobs-only" if args.jobs_only else "jobs-and-platform-reports"
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

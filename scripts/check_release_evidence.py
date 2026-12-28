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
import sys
import tempfile
from xml.etree import ElementTree as ET
import zipfile


if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import ci_aggregate, ci_platform_corpus
from scripts.ci_windows_focus import ADDON_PROBES, EXPORT_PROBES, WORKER_PROBES


# Jobs of each architecture that share the shards of a phase, as in correctness.yml.
SHARD_JOBS = {"x64": {"units": 6, "corpus": 3}, "arm64": {"units": 4, "corpus": 2}}


def shard_jobs(arch):
    """The shard indices of each sharded Linux job, as {(phase, job number): (check name, indices)}."""
    jobs = {}
    for phase, groups in SHARD_JOBS[arch].items():
        for number in range(groups):
            indices = range(number, ci_aggregate.SHARD_COUNTS[phase], groups)
            jobs[phase, number] = f"{phase} ({arch} shards {' '.join(map(str, indices))}) / phase", indices
    return jobs


ARM_JOB = ("Windows ARM64 native teams", "Scoped worker runtime (windows-11-arm)")
ARM_CASE = "test_scoped_jobs_drain_cancel_and_retire_partial_startup"

PR_REQUIRED = {
    ("format", "crank fmt --check"),
    ("compiler correctness", "detect docs-only change"),
    ("compiler correctness", "code changes"),
    ("compiler correctness", "reuse tested inputs"),
    ("compiler correctness", "kernel K0 checks (x64)"),
    ("compiler correctness", "kernel reproducible C (x64)"),
    ("compiler correctness", "kernel check cache (x64)"),
    ("benchmark cachegrind", "tools (x64) / tool versions"),
    ("benchmark cachegrind", "reuse tested inputs"),
    ("platforms Windows", "focused (windows-latest)"),
    ARM_JOB,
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
        *(name for name, _ in shard_jobs(arch).values()),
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
        required.update({"Unit tests", "Windows Wasm C exports"})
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

    for platform in PLATFORMS:
        run = platforms[platform]
        label = f"{platform} full run"
        record(label, run.get("headSha"))
        check_platform_jobs(platform, run, issues, optional_skips)

    return {"ok": not issues, "revisions": revisions, "issues": issues, "optional_skips": optional_skips}


def check_platform_jobs(platform, run, issues, optional_skips):
    expected = PLATFORMS[platform]
    label = f"{platform} full run"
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


# Pin the evidence by test identity so a deleted or skipped test cannot
# disappear behind a successful matrix job. Additional skips need review.
TEAM_CASES = {
    "tests.test_work_batch.WorkBatchTests." + name for name in (
        "test_reused_team_overwrites_cancelled_outputs",
        "test_clang_batches", "test_direct_batches",
        "test_native_batch_uses_one_group_for_each_dynamic_range",
        "test_native_pool_participates_drains_and_reuses_or_falls_back",
        "test_unused_team_has_no_native_startup_or_heap_calls",
        "test_unused_team_preserves_clang_wasm_core_sections",
        "test_unused_team_preserves_direct_wasm_core_sections",
    )
} | {"tests.test_wasm_workers_cli.WasmWorkersCliTests.test_scoped_team_reuse_shutdown_and_host_refusal"}


WINDOWS_REQUIRED = TEAM_CASES | set(WORKER_PROBES) | set(EXPORT_PROBES)


def one(pattern, text, label):
    matches = re.findall(pattern, text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError(f"expected exactly one {label}, found {len(matches)}")
    return matches[0]


# Keep the unittest discovery IDs. Platform pytest reports prefix them with "tests.".
INSTALLED_CASES = (
    "test_local_install.LocalInstallTests.test_relocated_install",
    "test_local_install.LocalInstallTests.test_installed_workspace_uses_member_entries_and_native_limits",
    "test_local_install.LocalInstallTests.test_relocated_explanations_name_installed_pages",
    "test_local_install.LocalInstallTests.test_installed_migration_walkthrough",
    "test_package_client.PackageClientTests.test_registry_update_survives_relocation_without_the_registry",
    "test_package_client.PackageClientTests.test_local_rebuild_and_review",
    "test_package_client.PackageClientTests.test_installed_check_tracks_import_repair_with_a_locked_package",
)


def record_install(installed, test, exclusions):
    reasons = [item["reason"] for item in exclusions]
    installed.append({"test": test, "status": "skipped" if reasons else "passed", "reasons": reasons})


def junit(data, cases, skipped, required, *, installed=None):
    root = ET.fromstring(data)
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError("expected one pytest suite")
    suite = root[0]
    tests = suite.findall("testcase")
    # Pytest totals include successful subtests which lack individual XML nodes.
    # Each skipped subtest adds a result to its parent testcase and the totals.
    if not tests or int(suite.attrib["tests"]) < sum(max(1, len(case)) for case in tests):
        raise ValueError("missing tests or incomplete JUnit count")
    if suite.get("errors") != "0" or suite.get("failures") != "0":
        raise ValueError("JUnit reported errors or failures")
    skip_count = 0
    for test in tests:
        name = f"{test.attrib['classname']}.{test.attrib['name']}"
        before = len(skipped)
        for result in test:
            if result.tag != "skipped" or len(result):
                raise ValueError(f"{name}: unsuccessful or unknown JUnit result")
            reason = result.get("message") or result.text
            if not reason or not reason.strip():
                raise ValueError(f"{name}: missing skip reason")
            skipped.append({"test": name, "reason": reason})
            skip_count += 1
        if installed is not None and name.startswith("tests."):
            case = name.removeprefix("tests.")
            if case in INSTALLED_CASES:
                record_install(installed, case, skipped[before:])
        if name in required:
            if len(test):
                raise ValueError(f"{name}: required test skipped")
            cases[name] += 1
    if suite.get("skipped") != str(skip_count):
        raise ValueError("incomplete JUnit skip count")
    return len(tests)


def job_log(directory, job_id):
    # Use raw Actions job logs, without the prefixes added by gh run view.
    raw = (directory / f"{job_id}.log").read_text(encoding="utf-8-sig")
    return re.sub(r"^\d{4}-\d\d-\d\dT[0-9:.]+Z ", "", raw, flags=re.MULTILINE)


def check_arm_probe(report, directory, pr, checkouts):
    # This job runs one verbose unittest and uploads no ZIP.
    try:
        job_row, = [row for row in pr["statusCheckRollup"]
                    if (row.get("workflowName"), row.get("name")) == ARM_JOB]
        url = job_row["detailsUrl"]
        match = JOB_URL.fullmatch(url)
        if not match or status(job_row) != "success":
            raise ValueError("expected successful probe job with Actions URL")
        commit = checkouts[match[1]]
        job = url.rsplit("/", 1)[1]
        log = re.sub(r"\x1b\[[0-9;]*m", "", job_log(directory, job))
        if commit not in log.splitlines():
            raise ValueError("checkout commit absent from log")
        case = f"test_windows_native_team.WindowsNativeTeam.{ARM_CASE}"
        result = one(rf"^{ARM_CASE} \({re.escape(case)}\) \.\.\. (.*)$", log, "SDK probe result")
        if result != "ok":
            raise ValueError(f"{case}: {result}")
        report["windows_arm64"] = {"job": job, "commit": commit, "test": case}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        report["issues"].append(f"Windows ARM64: {error}")
    report["ok"] = not report["issues"]


def check_checkout(report, root):
    # Discovery runs from the scripts' tree, even when --repo points elsewhere.
    if git_oid(root, "HEAD^{tree}") != report["revisions"]["nightly"]["tree"]:
        report["issues"].append("local verifier checkout differs from nightly tree")
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=normal"], cwd=root):
        report["issues"].append("local verifier checkout is dirty")
    report["ok"] = not report["issues"]


def platform_report(directory, platform, run, job, cases, engines):
    name = job["name"]
    job_id, run_id = job["databaseId"], run["databaseId"]
    if any(type(n) is not int or n <= 0 for n in (job_id, run_id)):
        raise ValueError("invalid job or run ID")
    log = job_log(directory, job_id)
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
    if platform == "Windows" and name.startswith("units 0/"):
        probes = re.findall(r"^PASS Windows Node directory adapter (\S+)$", log, re.MULTILINE)
        if Counter(probes) != Counter(ADDON_PROBES):
            raise ValueError("incomplete or duplicate Windows Node directory adapter evidence")
        result["directory_adapter_passes"] = sorted(probes)
    with zipfile.ZipFile(BytesIO(archive)) as report:
        if len(report.namelist()) != len(set(report.namelist())):
            raise ValueError("duplicate report member")
        if not name.startswith("corpus "):
            required = WINDOWS_REQUIRED if platform == "Windows" else TEAM_CASES
            shard_cases = Counter()
            result["installed_tools"] = []
            result["tests"] = junit(report.read("junit.xml"), shard_cases, result["skips"], required,
                                    installed=result["installed_tools"])
            result["required_passes"] = sorted(shard_cases.elements())
            cases.update(shard_cases)
        if platform == "macOS" or name.startswith("corpus "):
            corpus = report.read("corpus.log").decode("utf-8").replace("\r\n", "\n")
            count = one(r"^([1-9]\d*) of \1 runs passed; 0 file runs skipped by named backend gaps$",
                        corpus, "complete corpus summary")
            passed = re.findall(r"^ok +([^ ]+) \[([^\]]+)\] [\d.]+ s$", corpus, re.MULTILINE)
            if int(count) != len(passed) or len(set(passed)) != len(passed):
                raise ValueError("incomplete or duplicated corpus runs")
            index, total = (int(shard), 2) if platform == "macOS" else (0, 1)
            backends = ("all", "direct-wasm") if platform == "macOS" else ci_platform_corpus.BACKENDS
            expected = {(path.relative_to(ci_platform_corpus.ROOT).as_posix(), backend)
                        for path in ci_platform_corpus.files_with_tests(index, total) for backend in backends}
            actual = set(passed)
            if actual != expected:
                raise ValueError(f"wrong platform corpus inventory, missing {sorted(expected - actual)[:3]}, "
                                 f"unexpected {sorted(actual - expected)[:3]}")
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
        for test in sorted(WINDOWS_REQUIRED if platform == 'Windows' else TEAM_CASES):
            if cases[test] != 1:
                issues.append(f"{platform}: expected one passing {test}, found {cases[test]}")
        targets = ("all", "direct-wasm") if platform == "macOS" else ("interpreter", "native", "wasm", "direct-wasm")
        if engines != Counter(targets):
            issues.append(f"{platform}: missing or duplicate work-team-results backend coverage: {dict(engines)}")
    report["ok"] = not issues


LINUX_REQUIRED = {case.removeprefix("tests.") for case in TEAM_CASES} | {
    "test_wasi_tcp_batch.WasiTcpBatchTests." + name for name in (
        "test_two_dials_then_refuse_an_ungranted_third",
        "test_shared_listener_accepts_each_exact_peer_in_order",
        "test_invalid_grants_and_expired_budget_prevent_contact",
        "test_guest_trap_after_short_output_closes_the_active_socket",
    )
}


def linux_units(inventory, cases, skips, *, installed=None):
    outcomes = inventory["outcomes"]
    for index, item in enumerate(outcomes + inventory["fixture_events"]):
        before = len(skips)
        name = item["id"]
        for result in [item, *item.get("subtests", [])]:
            if result["outcome"] == "ok":
                continue
            if name in LINUX_REQUIRED:
                raise ValueError(f"{name}: required test or subtest did not pass")
            reason = result.get("reason") or result.get("detail")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"{name}: missing exclusion reason")
            skips.append({"test": result["id"], "reason": reason, "outcome": result["outcome"]})
        if installed is not None and index < len(outcomes) and name in INSTALLED_CASES:
            record_install(installed, name, skips[before:])
        if name in LINUX_REQUIRED:
            cases[name] += 1


def linux_job(directory, target, row, checkouts, prefix, stems, machine, cases):
    match = JOB_URL.fullmatch(row["detailsUrl"])
    if not match:
        raise ValueError("invalid job URL")
    run_id = match[1]
    job = row["detailsUrl"].rsplit("/", 1)[1]
    commit = checkouts[run_id]
    log = job_log(directory, job)
    if commit not in log.splitlines():
        raise ValueError("checkout commit absent from log")
    attempt, artifact = one(
        rf"^Artifact correctness-{prefix}-{run_id}-([1-9]\d*)\.zip successfully finalized\. Artifact ID ([1-9]\d*)$",
        log, "matching Linux shard upload")
    digest = one(r"^SHA256 digest of uploaded artifact zip is ([a-f0-9]{64})$", log, "upload digest")
    archive = (directory / f"{artifact}.zip").read_bytes()
    if hashlib.sha256(archive).hexdigest() != digest:
        raise ValueError("ZIP digest differs from upload")
    entry = {"job": job, "artifact": artifact, "sha256": digest, "skips": []}
    with zipfile.ZipFile(BytesIO(archive)) as bundle:
        names = bundle.namelist()
        if len(set(names)) != len(names):
            raise ValueError("duplicate report member")
        env = json.loads(bundle.read("ci/environment.json"))
        if env["commit"] != commit or env["machine"] != machine or env["git_status"]:
            raise ValueError("incorrect Linux environment or dirty checkout")
        versions = {tool: env["tools"][tool]["version"] for tool in ("clang", "node", "wasm-ld")}
        versions["python"] = env["python"]
        if not all(isinstance(v, str) and v.strip() for v in versions.values()):
            raise ValueError("missing Linux tool version")
        entry["tools"] = versions
        if {n for n in names if re.fullmatch(r"ci/(?:units|corpus|wasmtime)[^/]*\.json", n)} != {
                f"ci/{stem}.json" for stem in stems}:
            raise ValueError("wrong Linux shard receipts")
        for stem in stems:
            data = bundle.read(f"ci/{stem}.json")
            receipt = json.loads(data)
            if stem != "wasmtime" and receipt["shard_index"] != int(stem.split("-")[-1]):
                raise ValueError("wrong shard index")
            if stem.startswith("units"):
                linux_units(receipt["unit_inventory"], cases, entry["skips"],
                            installed=entry.setdefault("installed_tools", []))
            (target / f"{stem}.json").write_bytes(data)
    return (commit, run_id, attempt), entry


def check_linux(report, directory, pr, checkouts):
    # Reuse the CI aggregator's independent discovery, deterministic corpus
    # partition and Wasmtime schedule. Run from the clean candidate checkout.
    entries = report["linux_reports"] = {}
    jobs = {str(row.get("name")): row for row in rows(pr.get("statusCheckRollup"), "PR checks", report["issues"])
            if row.get("workflowName") == "compiler correctness"}
    linux_contexts = set()
    for arch, machine in (("x64", "x86_64"), ("arm64", "aarch64")):
        required = {f"Wasmtime ({arch}) / phase": (f"wasmtime-{arch}", ["wasmtime"])}
        for (phase, number), (name, indices) in shard_jobs(arch).items():
            required[name] = (f"{phase}-job-{number}-{arch}", [f"{phase}-shard-{i}" for i in indices])
        cases = Counter()
        contexts = set()
        with tempfile.TemporaryDirectory() as tmp:
            for name, (prefix, stems) in required.items():
                try:
                    context, entries[name] = linux_job(directory, Path(tmp), jobs[name], checkouts,
                                                       prefix, stems, machine, cases)
                    contexts.add(context)
                except (OSError, KeyError, TypeError, ValueError, zipfile.BadZipFile) as error:
                    report["issues"].append(f"Linux {name}: {error}")
            try:
                if len(contexts) != 1:
                    raise ValueError("expected one checkout, run and attempt")
                linux_contexts.update(contexts)
                commit, run_id, attempt = contexts.pop()
                ci_aggregate.validate(Path(tmp), arch=arch, machine=machine, commit=commit,
                                      run_id=run_id, attempt=attempt, unit_shards=ci_aggregate.SHARD_COUNTS['units'],
                                      corpus_shards=ci_aggregate.SHARD_COUNTS['corpus'])
                for test in sorted(LINUX_REQUIRED):
                    if cases[test] != 1:
                        raise ValueError(f"expected exactly one passing {test}")
            except (OSError, KeyError, TypeError, ValueError) as error:
                report["issues"].append(f"Linux {arch}: {error}")
    if len(linux_contexts) > 1:
        report["issues"].append("Linux architectures used different checkouts, runs or attempts")
    report["ok"] = not report["issues"]


def check_costs(report, path, repo):
    from scripts.check_team_costs import team_costs

    if path is None:
        report["issues"].append("scoped team evidence requires --team-costs")
    else:
        try:
            report["team_costs"] = team_costs(read_object(path), report["revisions"]["nightly"]["tree"], root=repo)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report["issues"].append(f"scoped team costs: {error}")
    report["ok"] = not report["issues"]


def check_skip_review(report, review):
    exclusions = [{"job": job, **skip} for key in ("platform_reports", "linux_reports")
                  for job, entry in sorted(report[key].items()) for skip in entry["skips"]]
    template = {"tree": report["revisions"]["nightly"]["tree"],
                "exclusions": [{**row, "justification": ""} for row in exclusions]}
    report["skip_review"] = template
    if review is None:
        if exclusions:
            report["issues"].append("test exclusions require --skip-review")
    else:
        rows = review.get("exclusions")
        if not isinstance(rows, list) or not all(isinstance(r, dict) and
                isinstance(r.get("justification"), str) and r["justification"].strip() for r in rows):
            report["issues"].append("each exclusion needs a written justification")
        elif {**review, "exclusions": [{**r, "justification": ""} for r in rows]} != template:
            report["issues"].append("skip review differs from candidate tree or exclusion inventory")
        else:
            report["skip_review"] = review
    report["ok"] = not report["issues"]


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
    parser.add_argument("--team-costs", type=Path, help="bench-changed last.json for the scoped team workload")
    parser.add_argument("--skip-review", type=Path, help="reviewed exclusions for this tree")
    args = parser.parse_args(argv)
    if args.jobs_only and (args.team_costs or args.skip_review):
        parser.error("--team-costs and --skip-review require --reports")
    try:
        platforms = {"Windows": read_object(args.windows), "macOS": read_object(args.macos)}
        pr, checkouts = read_object(args.pr), read_object(args.pr_checkouts)
        report = check(args.repo, args.nightly, pr, checkouts, platforms)
        if args.reports:
            check_reports(report, args.reports, platforms)
            if "nightly" in report["revisions"]:
                check_checkout(report, ci_platform_corpus.ROOT)
                check_arm_probe(report, args.reports, pr, checkouts)
                check_linux(report, args.reports, pr, checkouts)
                check_costs(report, args.team_costs, args.repo)
                check_skip_review(report, read_object(args.skip_review) if args.skip_review else None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        report = {"ok": False, "revisions": {}, "issues": [str(error)], "optional_skips": []}
    report["scope"] = "jobs-only" if args.jobs_only else "jobs-and-platform-and-linux-reports"
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

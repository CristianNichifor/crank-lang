#!/usr/bin/env python3
"""Group release exclusions and find same-test evidence. Never grants a waiver."""
import argparse
from collections import Counter, defaultdict
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET
import zipfile

if __package__:
    from .check_release_evidence import EXPORT_PROBES, LINUX_REQUIRED, TEAM_CASES, WINDOWS_REQUIRED
else:
    from check_release_evidence import EXPORT_PROBES, LINUX_REQUIRED, TEAM_CASES, WINDOWS_REQUIRED


def host(job):
    if job.endswith("(windows-latest)"):
        return "Windows"
    if job.endswith("(macos-latest)"):
        return "macOS"
    match = re.fullmatch(r"units \((x64|arm64) shards [0-9 ]+\) / phase", job)
    if not match:
        raise ValueError(f"unknown unit job {job}")
    return "Linux " + match[1]


def category(platform, row):
    test, reason = row["test"], row["reason"]
    required = WINDOWS_REQUIRED if platform == "Windows" else TEAM_CASES
    if test in required or (platform.startswith("Linux") and test in LINUX_REQUIRED):
        return "required test blocked"
    if "not yet traced" in reason or row.get("outcome") == "expected_failure":
        return "unexplained failure"
    if platform == "Windows" and test.startswith("tests.test_worker_grant_parity."):
        return "check dedicated directory step"
    if reason.startswith("platform gap on win32:"):
        return "declared Windows gap"
    if re.search(r"instruction counters|native counts|valgrind|UNIFIED_PORT_TESTS|portability interpreter", reason):
        return "measurement or harness"
    if platform == "Windows" and re.search(
            r"Linux|POSIX|ELF|Unix|/dev/|os\.fork|descriptor-relative|FIFOs|native (Darwin|macOS)", reason):
        return "other host facilities"
    if platform == "macOS" and re.search(r"^Linux|^requires Linux|^needs Linux", reason):
        return "other host facilities"
    if platform != "Windows" and re.search(
            r"^Windows|^CPython Windows|^Winsock|^requires (the Windows|NTFS|Windows)|"
            r"^needs (the Windows Node|Windows directory)", reason):
        return "other host facilities"
    if platform.startswith("Linux") and re.search(r"^requires native (Darwin|macOS)", reason):
        return "other host facilities"
    if reason in ("aarch64 only", "needs an x86-64 processor with FMA"):
        return "processor feature"
    if re.search(r"wasmtime", reason, re.I):
        return "Wasmtime dependency"
    if re.search(r"LLVM|Clang|lld|zig|GDB|SpiderMonkey|zlib|sanitizer|linker|objdump", reason, re.I):
        return "toolchain dependency"
    return "unexplained skip"


def passes(bundle):
    for name in bundle.namelist():
        if name == "junit.xml":
            for case in ET.fromstring(bundle.read(name)).iter("testcase"):
                if not len(case):
                    yield f"{case.attrib['classname']}.{case.attrib['name']}".removeprefix("tests.")
        elif re.fullmatch(r"ci/units-shard-\d+\.json", name):
            for case in json.loads(bundle.read(name))["unit_inventory"]["outcomes"]:
                if case["outcome"] == "ok" and all(sub["outcome"] == "ok" for sub in case["subtests"]):
                    yield case["id"]


# Track even entirely absent hosts. A different host's pass is never a substitute.
HOSTS = ("Linux x64", "Linux arm64", "macOS", "Windows")
GRANTS = "test_worker_grant_parity.WorkerGrantParityTests."
FILE = "test_wasm_worker_io_cancel.WasmWorkerCancellationTests."
SLOTS = "test_wasm_grant_slots.SlotTests."
OPERATIONS = {
    "file expiry with sibling": FILE + "test_expired_file_read_preserves_sibling_result",
    "file scope expiry": FILE + "test_expired_scope_gates_both_file_reads",
    "file retry after cancellation": FILE + "test_cancelled_file_reads_preserve_handles_for_retry",
    "socket handoff and resume": "test_wasm_worker_network.WasmWorkerNetworkTests.test_shared_socket_cancel_and_resume",
    "independent socket progress": SLOTS + "test_two_stalls_and_one_ready_peer",
    "socket rotation": SLOTS + "test_single_worker_rotates_stalled_grants",
    "directory write": GRANTS + "test_write_group_mutates_distinct_files_concurrently",
    "directory traversal": GRANTS + "test_directory_operations_and_symlink_boundary",
    "file write and sync": "test_general_file_io.GeneralFileIOTests.test_workers_write_and_sync_independent_handles",
}


def operation_review(witnesses, exclusions):
    """Report only unit evidence, including missing cases with no skip row."""
    skipped = defaultdict(list)
    for index, row in enumerate(exclusions):
        skipped[host(row["job"]), row["test"].removeprefix("tests.")].append(index)
    rows = []
    for platform in HOSTS:
        probes = {test.removeprefix("tests."): "scoped team" for test in TEAM_CASES}
        if platform.startswith("Linux"):
            for test in LINUX_REQUIRED:
                probes.setdefault(test, "WASI TCP")
        if platform == "Windows":
            probes.update({test.removeprefix("tests."): "Wasm C exports" for test in EXPORT_PROBES})
            probes[GRANTS + "test_windows_held_directory_rights_identity_and_cursor"] = "held directory"
        probes.update({test: operation for operation, test in OPERATIONS.items()})
        for test, operation in sorted(probes.items()):
            jobs = [job for job in witnesses.get(test, ()) if host(job) == platform]
            indices = skipped.get((platform, test), [])
            if indices:
                status = "conflicting" if jobs else "excluded"
            elif not jobs:
                status = "missing"
            else:
                status = "passed" if len(jobs) == 1 else "duplicate"
            rows.append({"host": platform, "operation": operation, "test": test,
                         "status": status, "passing_jobs": jobs, "exclusion_indices": indices})
    return rows


def review(evidence, directory):
    template = evidence["skip_review"]
    if template["tree"] != evidence["revisions"]["nightly"]["tree"]:
        raise ValueError("review tree mismatch")
    receipts, witnesses = {}, defaultdict(list)
    exclusions = []
    for section in ("platform_reports", "linux_reports"):
        for job, entry in sorted(evidence[section].items()):
            exclusions.extend({"job": job, **row} for row in entry["skips"])
            if not job.startswith("units"):
                continue
            data = (directory / f"{entry['artifact']}.zip").read_bytes()
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise ValueError(f"{job}: report digest differs")
            receipts[job] = {key: entry[key] for key in ("job", "artifact", "sha256")}
            with zipfile.ZipFile(BytesIO(data)) as bundle:
                results = Counter(passes(bundle))
            for test, count in results.items():
                witnesses[test].extend([job] * count)
    if exclusions != [{k: v for k, v in row.items() if k != "justification"} for row in template["exclusions"]]:
        raise ValueError("review inventory mismatch")
    groups, counts = defaultdict(list), defaultdict(Counter)
    for index, row in enumerate(exclusions):
        platform = host(row["job"])
        action = category(platform, row)
        matches = witnesses[row["test"].removeprefix("tests.")]
        frequencies = Counter(host(job) for job in matches)
        other = [job for job in matches if host(job) != platform and frequencies[host(job)] == 1]
        counts[platform][action] += 1
        groups[platform, action, row["reason"]].append(
            {"index": index, "test": row["test"], "job": row["job"], "other_host_passes": other})
    return {"tree": template["tree"], "issues": evidence["issues"], "receipts": receipts,
            "unit_operations": operation_review(witnesses, exclusions),
            "exclusions": len(exclusions), "by_host": counts,
            "groups": [{"host": h, "category": c, "reason": r, "cases": rows}
                       for (h, c, r), rows in sorted(groups.items())]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path, help="check_release_evidence.py --reports output")
    parser.add_argument("reports", type=Path, help="same directory of raw ZIPs used for verification")
    args = parser.parse_args()
    print(json.dumps(review(json.loads(args.evidence.read_text(encoding="utf-8")), args.reports), indent=2))


if __name__ == "__main__":
    main()

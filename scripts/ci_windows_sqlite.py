"""Probe WinSQLite3 and optionally require native Crank application tests on the same host."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import platform
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tests/support/winsqlite3-probe.c"
WRAPPER = ROOT / "libraries/sqlite/api.crk"
LIMITS = ("Standalone C probe only. No Crank application, Windows ARM64 or deployment qualification. "
          "The import library digest identifies the SDK input, not the runtime DLL. "
          "Opening ordinary files with NOFOLLOW does not establish link handling.")


class Unavailable(Exception):
    """The runner lacks an input needed to collect evidence."""


def sdk_files(env):
    root = env.get("WindowsSdkDir", "")
    version = env.get("WindowsSDKVersion", "").rstrip("/\\")
    if not root or not Path(root).is_absolute() or not re.fullmatch(r"\d+(?:\.\d+){3}", version):
        raise Unavailable("Expected the selected WindowsSdkDir and WindowsSDKVersion from Visual Studio")
    return (Path(root) / "Include" / version / "um/winsqlite/winsqlite3.h",
            Path(root) / "Lib" / version / "um/x64/winsqlite3.lib")


def receipt(path):
    if not path.is_file():
        raise Unavailable(f"Missing SDK input {path}")
    return {"path": str(path), "resolved_path": str(path.resolve(strict=True)),
            "sha256": sha256(path.read_bytes()).hexdigest()}


def required_symbols(source):
    names = sorted(set(re.findall(r'^extern "C" fn (sqlite3_\w+)\(', source, re.MULTILINE)))
    if not names:
        raise ValueError("No SQLite imports found in the Crank wrapper")
    return names


def check_header(includes, selected):
    paths = re.findall(r"^Note: including file:\s*(.+?winsqlite3\.h)\s*$", includes, re.I | re.M)
    if {PureWindowsPath(path) for path in paths} != {PureWindowsPath(selected)}:
        raise ValueError(f"Expected {selected} in the compiler include trace, got {paths}")


def check_library(headers):
    # dumpbin writes both ordinary COFF headers and short import records.
    machines = {x.lower() for x in re.findall(r"^\s*machine\s*:\s*([0-9a-f]+)\b", headers, re.I | re.M)}
    dlls = {x.lower() for x in re.findall(r"^\s*dll name\s*:\s*(\S+)", headers, re.I | re.M)}
    if machines != {"8664"} or dlls != {"winsqlite3.dll"}:
        raise ValueError(f"Expected x64 WinSQLite3 import records, found {sorted(machines)}, {sorted(dlls)}")


def check_imports(imports, required):
    # The dump is filtered by DLL. A statically linked implementation or
    # symbols from another provider cannot establish this provider's ABI.
    if not re.search(r"^\s*winsqlite3\.dll\s*$", imports, re.I | re.M):
        raise ValueError("The executable has no WinSQLite3.dll imports")
    missing = set(required) - set(re.findall(r"\bsqlite3_\w+\b", imports))
    if missing:
        raise ValueError(f"Missing wrapper imports {sorted(missing)}")


def read_results(text):
    results = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            if key in results:
                raise ValueError(f"Duplicate result {key}")
            results[key] = value
    return results


def check_results(results, system_root):
    for key in ("store", "index", "errors", "status"):
        if results.get(key) != "pass":
            raise ValueError(f"Missing or failed stage {key}")
    if not results.get("version") or not results.get("sdk_version") or results.get("sdk_nofollow") not in ("0", "1"):
        raise ValueError("Missing SQLite version or SDK feature evidence")
    expected = PureWindowsPath(system_root) / "System32/winsqlite3.dll"
    if PureWindowsPath(results.get("dll_path", "")) != expected:
        raise ValueError(f"Expected the system SQLite at {expected}")


def measure(report, out, work):
    if sys.platform != "win32" or platform.machine().lower() not in ("amd64", "x86_64") or sys.maxsize <= 2**32:
        raise Unavailable("The probe requires native Windows x64")
    header, library = sdk_files(os.environ)
    report["header"] = receipt(header)
    report["library"] = receipt(library)
    compiler, dumpbin = shutil.which("clang-cl"), shutil.which("dumpbin")
    if not compiler or not dumpbin or not shutil.which("lld-link"):
        raise Unavailable("Expected clang-cl, lld-link and dumpbin in the x64 development shell")
    report["compiler"] = compiler
    report["dumpbin"] = dumpbin

    def run(stage, *args):
        report["stage"] = stage
        result = subprocess.run(args, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace", timeout=90)
        (out / f"{stage}.txt").write_text(result.stdout, encoding="utf-8")
        if stage == "runtime":
            report["runtime"] = read_results(result.stdout)
        if result.returncode:
            raise ValueError(f"{stage} exited with {result.returncode}. See {stage}.txt")
        return result.stdout

    report["compiler_version"] = run("compiler", compiler, "--version").splitlines()[0]
    check_library(run("library", dumpbin, "/nologo", "/headers", library))
    report["required"] = required_symbols(WRAPPER.read_text(encoding="utf-8"))
    exe = work / "probe.exe"
    includes = run("link", compiler, "/nologo", "--target=x86_64-pc-windows-msvc", "-fuse-ld=lld",
                   "/std:c11", "/W4", "/WX", "/TC", "/showIncludes", f"/imsvc{header.parents[1]}",
                   SOURCE, f"/Fe{exe}", "/link", "/machine:x64", library)
    check_header(includes, header)
    check_imports(run("imports", dumpbin, "/nologo", "/imports:winsqlite3.dll", exe), report["required"])
    if receipt(header) != report["header"] or receipt(library) != report["library"]:
        raise ValueError("An SDK input changed during compilation")
    run("runtime", exe)
    check_results(report["runtime"], os.environ["SystemRoot"])


def probe(out):
    out.mkdir(parents=True, exist_ok=True)
    report = {"revision": os.getenv("GITHUB_SHA"), "host": platform.platform(),
              "machine": platform.machine(), "sdk": os.getenv("WindowsSDKVersion"),
              "stage": "discovery", "limitations": LIMITS}
    try:
        with tempfile.TemporaryDirectory() as work:
            measure(report, out, Path(work))
        report["status"] = "pass"
    except (Unavailable, ValueError, OSError, subprocess.SubprocessError) as error:
        report.update(status="unavailable" if isinstance(error, Unavailable) else "failed", reason=str(error))
    data = json.dumps(report, indent=2)
    (out / "report.json").write_text(data + "\n", encoding="utf-8")
    print(data)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            print(f"### WinSQLite3 x64 probe\n\n{LIMITS}\n\n```json\n{data}\n```", file=file)
    return int(report["status"] != "pass")


def application_tests():
    """Run all three native suites except the Unix sanitizer build."""
    import unittest

    from tests.test_doc_site_index import DocSiteIndexDependencyTests, DocSiteIndexTests
    from tests.test_sqlite_store import SqliteStoreTests

    names = []
    for case in (SqliteStoreTests, DocSiteIndexTests, DocSiteIndexDependencyTests):
        methods = unittest.defaultTestLoader.getTestCaseNames(case)
        if case is SqliteStoreTests:
            methods.remove("test_native_sanitizers_on_binary_batch_and_rollback")
        if not methods:
            raise ValueError(f"No Windows tests for {case.__name__}")
        names.extend(f"{case.__module__}.{case.__name__}.{method}" for method in methods)
    return names


def applications(out):
    from scripts.ci_tool_tests import run

    names = application_tests()
    passed = run(names)  # A skip, including a missing SDK, fails the job.
    status = "pass" if passed else "failed"
    report = {"revision": os.getenv("GITHUB_SHA"), "sdk": os.getenv("WindowsSDKVersion"),
              "status": status, "selected": names}
    (out / "applications.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            print(f"### Crank SQLite store and documentation index on Windows x64\n\n"
                  f"Selected {len(names)} native tests. Result **{status}**. "
                  "The Unix sanitizer build runs separately.", file=file)
    return int(not passed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--applications", action="store_true", help="Require Crank applications after the C probe")
    args = parser.parse_args()
    code = probe(args.output)
    if not code and args.applications:
        sys.path.insert(0, str(ROOT))
        code = applications(args.output)
    sys.exit(code)

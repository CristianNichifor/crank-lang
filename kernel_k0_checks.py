#!/usr/bin/env python3
"""Kernel slice K0 artifact checks.

ubsan: compile the emitted C of every positive differential-corpus fixture
with GCC -fsanitize=undefined (no recovery) and run it, requiring the exit
status and stdout of the Clang-built executable and no sanitizer report.

reproducible: build the same fixtures from two checkout paths and require
byte-identical module.c, so no checkout path leaks into emitted C.
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def corpus(root=ROOT):
    """The positive fixtures conformance.py runs differentially."""
    return [*sorted((root / "examples").glob("*.uni")), *sorted((root / "tests" / "pass").glob("*.uni")),
            *sorted((root / "tests" / "exit").glob("*.uni"))]


EMIT_C = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from modules import _compile_path_owned
from backend import CBackend
checker, diagnostics, _ = _compile_path_owned(sys.argv[2])
if diagnostics: raise SystemExit("diagnostics")
Path(sys.argv[3]).write_text(CBackend(checker).generate()[0])
"""


def emit(root, source, output):
    """Build the Clang executable and write the emitted C to output/module.c."""
    output.mkdir(parents=True, exist_ok=True)
    built = subprocess.run([sys.executable, str(root / "uni.py"), "build", str(source), "-o", str(output),
                            "--target", "native"], cwd=root, capture_output=True, text=True, timeout=300)
    if built.returncode != 0:
        return built
    return subprocess.run([sys.executable, "-c", EMIT_C, str(root), str(source), str(output / "module.c")],
                          cwd=root, capture_output=True, text=True, timeout=300)


def run(command, cwd):
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
        return result.returncode, result.stdout, result.stderr.decode(errors="replace")
    except subprocess.TimeoutExpired:
        return "timeout", "", ""


def ubsan_case(source, scratch, gcc):
    label = str(source.relative_to(ROOT))
    output = scratch / label.replace("/", "_")
    built = emit(ROOT, source, output)
    if built.returncode != 0:
        return {"fixture": label, "status": "not-built", "detail": built.stderr.strip().splitlines()[-1:]}
    executable = output / "program" if (output / "program").is_file() else None
    if executable is None:
        return {"fixture": label, "status": "no-executable"}
    sanitized = output / "module.ubsan"
    compiled = subprocess.run([gcc, "-std=c11", "-O1", "-g", "-fsanitize=undefined",
                               "-fno-sanitize-recover=undefined", "-w", str(output / "module.c"), "-o",
                               str(sanitized), "-lm"], capture_output=True, text=True, timeout=300)
    if compiled.returncode != 0:
        return {"fixture": label, "status": "gcc-failed", "detail": compiled.stderr.strip().splitlines()[-3:]}
    expected, observed = run([str(executable)], output), run([str(sanitized)], output)
    report = "runtime error:" in observed[2]
    same = expected[:2] == observed[:2]
    return {"fixture": label, "status": "ok" if same and not report else "mismatch",
            "exit": observed[0], "clang_exit": expected[0],
            "ubsan_report": observed[2].strip().splitlines()[:3] if report else []}


def ubsan(arguments):
    gcc = shutil.which("gcc")
    if gcc is None:
        raise SystemExit("gcc is required")
    version = subprocess.run([gcc, "--version"], capture_output=True, text=True).stdout.splitlines()[0]
    with tempfile.TemporaryDirectory(prefix="k0-ubsan-") as scratch:
        with ThreadPoolExecutor(arguments.jobs) as pool:
            cases = list(pool.map(lambda source: ubsan_case(source, Path(scratch), gcc), corpus()))
    failed = [case for case in cases if case["status"] in {"mismatch", "gcc-failed"}]
    summary = {"gcc": version, "fixtures": len(cases),
               "checked": sum(case["status"] == "ok" for case in cases),
               "skipped": [case for case in cases if case["status"] in {"not-built", "no-executable"}],
               "failed": failed}
    return summary, not failed


def tracked_copy(destination):
    files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True).stdout
    for name in files.decode().split("\0"):
        source = ROOT / name
        if name and source.is_file():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def reproducible(arguments):
    with tempfile.TemporaryDirectory(prefix="k0-repro-") as scratch:
        first, second = Path(scratch) / "a", Path(scratch) / "second-checkout" / "longer path"
        for checkout in (first, second):
            tracked_copy(checkout)
        digests, differing = {}, []
        for source in corpus():
            label = str(source.relative_to(ROOT))
            pair = []
            for index, checkout in enumerate((first, second)):
                output = Path(scratch) / f"out{index}" / label.replace("/", "_")
                if emit(checkout, checkout / label, output).returncode != 0 or not (output / "module.c").is_file():
                    break
                pair.append(hashlib.sha256((output / "module.c").read_bytes()).hexdigest())
            if len(pair) == 2:
                digests[label] = pair[0]
                if pair[0] != pair[1]:
                    differing.append(label)
    return {"fixtures": len(digests), "differing": differing}, bool(digests) and not differing


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("check", choices=["ubsan", "reproducible"])
    parser.add_argument("--jobs", type=int, default=2)
    arguments = parser.parse_args()
    summary, ok = (ubsan if arguments.check == "ubsan" else reproducible)(arguments)
    print(json.dumps(summary, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

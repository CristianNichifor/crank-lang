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

ROOT = Path(__file__).resolve().parents[2]


def corpus(root=ROOT):
    """The positive fixtures conformance.py runs differentially."""
    return [*sorted((root / "examples").glob("*.crk")), *sorted((root / "tests" / "pass").glob("*.crk")),
            *sorted((root / "tests" / "exit").glob("*.crk"))]


EMIT_C = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from crank_lang.frontend.modules import _compile_path_owned
from crank_lang.backends.c.backend import CBackend
checker, diagnostics, _ = _compile_path_owned(sys.argv[2])
if diagnostics: raise SystemExit("diagnostics")
Path(sys.argv[3]).write_text(CBackend(checker).generate()[0])
"""


def emit_c(root, source, output):
    """Write the emitted C to output/module.c."""
    output.mkdir(parents=True, exist_ok=True)
    return subprocess.run([sys.executable, "-c", EMIT_C, str(root), str(source), str(output / "module.c")],
                          cwd=root, capture_output=True, text=True, timeout=300)


def emit(root, source, output):
    """Build the Clang executable and write the emitted C to output/module.c."""
    output.mkdir(parents=True, exist_ok=True)
    built = subprocess.run([sys.executable, str(root / "crank"), "build", str(source), "-o", str(output),
                            "--target", "native"], cwd=root, capture_output=True, text=True, timeout=300)
    return built if built.returncode != 0 else emit_c(root, source, output)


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
        if name and (source.is_file() or source.is_symlink()):
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            # Preserve the checkout's relative links, including the directory
            # used for graph-analyzer imports. Only tracked files are copied.
            if source.is_symlink():
                target.symlink_to(source.readlink(), target_is_directory=source.is_dir())
            else:
                shutil.copy2(source, target)


def reproducible_case(source, scratch, checkouts):
    """The fixture's label and the digest of its C from each checkout; a checkout that emits none adds no digest."""
    label = str(source.relative_to(ROOT))
    digests = []
    for index, checkout in enumerate(checkouts):
        output = scratch / f"out{index}" / label.replace("/", "_")
        if emit_c(checkout, checkout / label, output).returncode == 0:
            digests.append(hashlib.sha256((output / "module.c").read_bytes()).hexdigest())
    return label, digests


def reproducible(arguments):
    with tempfile.TemporaryDirectory(prefix="k0-repro-") as temporary:
        scratch = Path(temporary)
        checkouts = scratch / "a", scratch / "second-checkout" / "longer path"
        for checkout in checkouts:
            tracked_copy(checkout)
            # Each fixture starts a Python process per checkout; compile the modules of both once.
            subprocess.run([sys.executable, str(ROOT / "scripts/compile_bytecode.py"), str(checkout)], check=True)
        with ThreadPoolExecutor(arguments.jobs) as pool:
            cases = list(pool.map(lambda source: reproducible_case(source, scratch, checkouts), corpus()))
    compared = [(label, digests) for label, digests in cases if len(digests) == 2]
    differing = [label for label, (first, second) in compared if first != second]
    skipped = [label for label, digests in cases if len(digests) != 2]
    return {"fixtures": len(compared), "differing": differing, "skipped": skipped}, bool(compared) and not differing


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

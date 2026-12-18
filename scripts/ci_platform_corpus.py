#!/usr/bin/env python3
"""Run crank test over the tests of the pass corpus on each backend this platform has.

The platforms workflow runs it on macOS and Windows. A backend that cannot run
on this platform yet is skipped by name: the reason and the number of files
it skips are printed, and the run never skips anything else.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")
# The backends that cannot run here yet, and why; see docs/guides/ci.md.
GAPS = {
    "win32": {
        "native": "crank test runs each native test in a forked child of Python "
                  "(crank_lang/tooling/run_tests.py run_native) and Windows has no fork",
    },
}


def files_with_tests(shard_index, shard_count):
    found = [path for path in sorted((ROOT / "tests/pass").glob("*.crk"))
             if re.search(r'^test "', path.read_text(encoding="utf-8"), re.M)]
    return found[shard_index::shard_count]


def run(path, backend):
    started = time.monotonic()
    done = subprocess.run([sys.executable, str(ROOT / "crank"), "test", str(path), "--backend", backend],
                          cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    return path, backend, done, time.monotonic() - started


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    args = parser.parse_args()
    gaps = GAPS.get(sys.platform, {})
    backends = [backend for backend in BACKENDS if backend not in gaps]
    files = files_with_tests(args.shard_index, args.shard_count)
    # all is the interpreter, native and Wasm from one build; direct-wasm runs on its own.
    runs = ["all", "direct-wasm"] if not gaps else backends
    print(f"{len(files)} files with tests on {sys.platform}; backends: {', '.join(backends)}", flush=True)
    for backend, why in gaps.items():
        print(f"SKIP backend {backend} for {len(files)} files: {why}", flush=True)
    failed = []
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for path, backend, done, seconds in pool.map(lambda job: run(*job), [(f, b) for f in files for b in runs]):
            name = path.relative_to(ROOT).as_posix()
            if done.returncode:
                failed.append(f"{name} [{backend}]")
                print(f"FAIL {name} [{backend}] exit {done.returncode} in {seconds:.1f} s\n{done.stdout}{done.stderr}", flush=True)
            else:
                print(f"ok   {name} [{backend}] {seconds:.1f} s", flush=True)
    print(f"{len(files) * len(runs) - len(failed)} of {len(files) * len(runs)} runs passed; "
          f"{sum(len(files) for _ in gaps)} file runs skipped by named backend gaps", flush=True)
    for line in failed: print(f"failed: {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

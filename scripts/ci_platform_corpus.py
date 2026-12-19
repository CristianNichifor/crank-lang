#!/usr/bin/env python3
"""Run crank test over the tests of the pass corpus on each backend this platform has.

Windows reports each backend separately so the evidence checker can verify
native execution for every file. macOS keeps its existing combined runs.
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
    files = files_with_tests(args.shard_index, args.shard_count)
    runs = BACKENDS if sys.platform == "win32" else ("all", "direct-wasm")
    print(f"{len(files)} files with tests on {sys.platform}; backends: {', '.join(BACKENDS)}", flush=True)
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
          "0 file runs skipped by named backend gaps", flush=True)
    for line in failed: print(f"failed: {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

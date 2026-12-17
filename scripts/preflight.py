#!/usr/bin/env python3
"""Run the pull-request gates of CI on this machine, side by side.

    python3 scripts/preflight.py                 # every gate that runs locally
    python3 scripts/preflight.py --jobs 8        # fewer busy processes
    python3 scripts/preflight.py --only units corpus
    python3 scripts/preflight.py --cachegrind    # also the instruction-count gate

The gates are those of the workflows that block a pull request:
format (crank fmt --check), documentation examples, unit tests, the fixture
corpus, the Wasmtime phase, the kernel K0 checks and the check-cache agreement
(correctness.yml), and, with --cachegrind, the Cachegrind instruction gate
against the merge base with origin/dev (benchmark-cachegrind.yml; needs
Valgrind). Unit tests run under pytest-xdist; the corpus runs its four CI shards
at once with the aggregate's union checks. ARM64 runs only in CI.

Logs go to outputs/preflight/<gate>.log. Exit status 0 means every selected
gate passed; skipped gates are listed, so a partial pass never reads as a full one.
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def check_cache_command():
    files = sorted(str(p.relative_to(ROOT)) for d in ('tests/pass', 'tests/reject')
                   for p in (ROOT / d).glob('*.crk'))
    # Same rule as the CI step: any output naming the check cache, or a
    # traceback, fails; other diagnostics are the fixture's own.
    script = ("import subprocess,sys\n"
              "from concurrent.futures import ThreadPoolExecutor\n"
              "def one(f):\n"
              "    r=subprocess.run([sys.executable,'crank.py','check','--cache','verify',f],capture_output=True,text=True)\n"
              "    return [f+': '+l for l in (r.stdout+r.stderr).splitlines() if 'the check cache' in l or 'Traceback' in l]\n"
              "with ThreadPoolExecutor(int(sys.argv[1])) as p: bad=[l for ls in p.map(one,sys.argv[2:]) for l in ls]\n"
              "print('\\n'.join(bad)); sys.exit(1 if bad else 0)\n")
    return lambda jobs: [PY, '-c', script, str(jobs), *files]


def crk_files():
    names = subprocess.check_output(['git', 'ls-files', '-z', '*.crk', ':!examples/config-arena-report.crk'],
                                    cwd=ROOT).decode().split('\0')
    return [n for n in names if n]


def cachegrind_script(scratch):
    base = subprocess.check_output(['git', 'merge-base', 'origin/dev', 'HEAD'], cwd=ROOT, text=True).strip()
    tree, cg = scratch / 'base-tree', scratch / 'cg'
    return [
        ['git', 'worktree', 'add', '--detach', str(tree), base],
        [PY, 'scripts/bench_cachegrind.py', 'build', '--tree', str(tree), '--out', str(cg / 'base')],
        [PY, 'scripts/bench_cachegrind.py', 'build', '--tree', '.', '--out', str(cg / 'candidate')],
        [PY, 'scripts/bench_cachegrind.py', 'cachegrind', '--base', str(cg / 'base'),
         '--candidate', str(cg / 'candidate'), '--out', str(cg / 'report'), '--base-commit', base],
    ], ['git', 'worktree', 'remove', '--force', str(tree)]


# name: (cores it keeps busy, commands given the core share)
def gates(jobs, scratch):
    kernel_jobs = max(1, min(4, jobs // 4))
    return {
        'format': (1, lambda: [[PY, 'crank', 'fmt', '--check', '--skip-invalid', *crk_files()]]),
        'docs': (1, lambda: [[PY, 'crank', 'test', 'docs', '--docs'], [PY, 'crank', 'test', 'SPEC.md', '--docs'],
                             [PY, 'crank', 'test', 'core', '--docs']]),
        'units': (None, lambda: [[PY, '-m', 'pytest', '-q', '-n', str(max(2, jobs - 4)), '-p', 'no:cacheprovider',
                                  'tests']]),
        'corpus': (4, lambda: [[PY, 'crank', 'verify', '--parallel', '--phase', 'corpus', '--jobs', '4']]),
        'wasmtime': (1, lambda: [[PY, 'scripts/check_wasmtime.py', '--output-dir',
                                  str(scratch / 'wasmtime')]]),
        'kernel': (kernel_jobs, lambda: [[PY, 'tools/checks/kernel_k0_checks.py', 'ubsan', '--jobs', str(kernel_jobs)],
                                         [PY, 'tools/checks/kernel_k0_checks.py', 'reproducible', '--jobs',
                                          str(kernel_jobs)]]),
        'check-cache': (kernel_jobs, lambda: [check_cache_command()(kernel_jobs)]),
    }


def run_gate(name, commands, log_dir, results, cleanup=None):
    start = time.monotonic()
    log = log_dir / f'{name}.log'
    code = 0
    try:
        with log.open('w') as out:
            for command in commands:
                out.write('$ ' + ' '.join(map(str, command))[:400] + '\n')
                out.flush()
                code = subprocess.run(command, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL).returncode
                if code:
                    break
    except (OSError, subprocess.SubprocessError) as error:
        code = f'error: {error}'
    finally:
        if cleanup:
            subprocess.run(cleanup, cwd=ROOT, capture_output=True)
    results[name] = (code, time.monotonic() - start, log)
    status = 'ok' if code == 0 else f'FAILED ({code})'
    print(f'  {name:<12} {status:<12} {results[name][1]:7.1f}s  {log.relative_to(ROOT)}', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--jobs', type=int, default=min(14, os.cpu_count() or 4),
                        help='Busy processes to aim for (default: 14, or the core count if fewer)')
    parser.add_argument('--only', nargs='+', metavar='GATE', help='Run only these gates')
    parser.add_argument('--skip', nargs='+', default=[], metavar='GATE', help='Leave out these gates')
    parser.add_argument('--cachegrind', action='store_true',
                        help='Also run the Cachegrind instruction gate against the merge base (needs Valgrind)')
    args = parser.parse_args(argv)
    os.environ.setdefault('PYTHONDONTWRITEBYTECODE', '1')
    scratch = Path(tempfile.mkdtemp(prefix='crank-preflight-'))
    table = gates(args.jobs, scratch)
    names = list(table)
    unknown = set(args.only or []) | set(args.skip)
    unknown -= set(names) | {'cachegrind'}
    if unknown:
        parser.error(f'unknown gate: {", ".join(sorted(unknown))}; gates: {", ".join(names)}, cachegrind')
    selected = [n for n in (args.only or names) if n in table and n not in args.skip]
    if 'wasmtime' in selected:
        try:
            import wasmtime  # noqa: F401
        except ImportError:
            print('wasmtime: the pinned Wasmtime package is missing; install it with\n'
                  '  python3 -m pip install --require-hashes --only-binary=:all: -r scripts/ci_requirements.txt\n'
                  'or pass --skip wasmtime (the gate then still runs in CI).', file=sys.stderr)
            return 2
    log_dir = ROOT / 'outputs' / 'preflight'
    log_dir.mkdir(parents=True, exist_ok=True)
    plan = [(n, table[n][1](), None) for n in selected]
    if args.cachegrind or (args.only and 'cachegrind' in args.only):
        if 'cachegrind' not in args.skip:
            if not shutil.which('valgrind'):
                parser.error('--cachegrind needs valgrind on PATH')
            commands, cleanup = cachegrind_script(scratch)
            plan.append(('cachegrind', commands, cleanup))
    left_out = [n for n in [*names, 'cachegrind'] if n not in {p[0] for p in plan}]
    print(f'Running {len(plan)} gates at once ({", ".join(p[0] for p in plan)}); '
          f'aiming for {args.jobs} busy processes', flush=True)
    results = {}
    started = time.monotonic()
    threads = [threading.Thread(target=run_gate, args=(n, c, log_dir, results, k)) for n, c, k in plan]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    shutil.rmtree(scratch, ignore_errors=True)
    failed = [n for n, (code, _, _) in results.items() if code != 0]
    print(f'\nPreflight {"FAILED: " + ", ".join(failed) if failed else "passed"} in '
          f'{time.monotonic() - started:.0f}s', flush=True)
    if left_out:
        print(f'Not run here: {", ".join(left_out)}; CI still runs them (and ARM64).', flush=True)
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())

#!/usr/bin/env python3
"""Run the pull-request gates of CI on this machine, side by side.

    python3 scripts/preflight.py --suggest       # list direct test classes without running anything
    python3 scripts/preflight.py --quick         # before a push: formatting and the unit tests worth running first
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

--quick is a filter of about three minutes on 8 processes, not a gate: every fast unit test module and the slow ones
most related to the files changed since --base (scripts/test_selection.py). It lists what it leaves to CI.

Logs go to outputs/preflight/<gate>.log. Exit status 0 means every selected
gate passed; skipped gates are listed, so a partial pass never reads as a full one.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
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
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import test_selection  # noqa: E402
from scripts.compile_bytecode import compile_bytecode  # noqa: E402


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


def quick(base, budget, jobs, only_list=False):
    """Run the formatting gate and the chosen unit test modules; 1 when one fails."""
    choice = test_selection.select(ROOT, base, budget, jobs)
    picked, left, times = choice['picked'], choice['left'], choice['times']
    stem = {test: Path(test).stem for test in picked + left}
    print(f"{len(choice['changed'])} files changed since {base}: running {len(picked)} of {len(choice['tests'])} unit "
          f'test modules on {jobs} processes', flush=True)
    related = [test for test in left if test in choice['scores']]
    if left:
        print(f'Left to CI: {len(left)} slow modules, {len(related)} of them related to the change, first '
              + ', '.join(f'{stem[test]} ({times[stem[test]]:.0f} s)' for test in related[:8]), flush=True)
    if only_list:
        print('\n'.join(picked))
        return 0
    logs = ROOT / 'outputs' / 'preflight' / 'quick'
    shutil.rmtree(logs, ignore_errors=True)
    logs.mkdir(parents=True)
    # The compiler lists every folder above a source to find its crank.toml, and /tmp can hold tens of
    # thousands of files. A folder for this run alone also takes along what a stopped test leaves behind.
    shared = Path('/var/tmp')
    scratch = tempfile.TemporaryDirectory(prefix='crank-', dir=shared if sys.platform == 'linux' and shared.is_dir() else None,
                                          ignore_cleanup_errors=True)
    environment = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(ROOT), str(ROOT / 'tests')]), 'TMPDIR': scratch.name}
    commands = [('format', gates(jobs, None)['format'][1]()[0])]
    for group, part, parts in test_selection.batches(picked, times, jobs):
        name = stem[group[0]] + (f'-and-{len(group) - 1}-more' if len(group) > 1 else '') + (f'-{part}' if part else '')
        commands.append((name, [PY, 'scripts/test_selection.py', '--run', *(stem[test] for test in group),
                                '--part', str(part), str(parts)]))

    def run(item):
        name, command = item
        log = logs / f'{name}.log'
        with log.open('w') as out:
            try:
                code = subprocess.run(command, cwd=ROOT, env=environment, stdout=out, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, timeout=900).returncode
            except subprocess.TimeoutExpired:
                code = 'timeout after 900 s'
        return name, code, log
    started = time.monotonic()
    failed = 0
    with scratch, ThreadPoolExecutor(jobs) as pool:
        for name, code, log in pool.map(run, commands):
            if code:
                failed += 1
                bad = [line for line in log.read_text(errors='replace').splitlines()
                       if line.startswith(('FAIL: ', 'ERROR: '))]
                print(f'  {name} FAILED ({code})  {log.relative_to(ROOT)}', *bad, sep='\n    ', flush=True)
    print(f'Quick check {"FAILED" if failed else "passed"} in {time.monotonic() - started:.0f}s; '
          'CI still runs every test, the corpus and ARM64.', flush=True)
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--jobs', type=int,
                        help='Busy processes to aim for (default: 14, with --quick 8, or the core count if fewer)')
    parser.add_argument('--only', nargs='+', metavar='GATE', help='Run only these gates')
    parser.add_argument('--skip', nargs='+', default=[], metavar='GATE', help='Leave out these gates')
    parser.add_argument('--cachegrind', action='store_true',
                        help='Also run the Cachegrind instruction gate against the merge base (needs Valgrind)')
    parser.add_argument('--quick', action='store_true',
                        help='Only formatting and the unit test modules worth running before a push')
    parser.add_argument('--suggest', nargs='*', metavar='PATH',
                        help='List direct test suggestions for repository paths or the current diff, without running tests')
    parser.add_argument('--base', default='origin/dev', help='Base revision for --quick and --suggest')
    parser.add_argument('--budget', type=int, default=150, metavar='SECONDS', help='With --quick: time to aim for')
    parser.add_argument('--list', action='store_true', help='With --quick: print the chosen modules, run nothing')
    args = parser.parse_args(argv)
    if args.suggest is not None:
        paths = [Path(name).as_posix() for name in args.suggest] or test_selection.changed_files(ROOT, args.base)
        found = list(test_selection.suggestions(test_selection.Files(ROOT), paths))
        print(f'{len(found)} direct test suggestions. No tests run. CI still runs the full suite.')
        for name, targets in found:
            print(f'{name}  # {", ".join(targets)}')
        return 0
    if args.list and not args.quick:
        parser.error('--list requires --quick')
    if not args.list:
        os.environ.setdefault('PYTHONDONTWRITEBYTECODE', '1')
        # The setting above would make each of the many crank processes compile the compiler's modules again.
        compile_bytecode(ROOT)
    if args.quick:
        return quick(args.base, args.budget, args.jobs or min(8, os.cpu_count() or 4), args.list)
    args.jobs = args.jobs or min(14, os.cpu_count() or 4)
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

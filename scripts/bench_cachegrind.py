#!/usr/bin/env python3
"""Deterministic native benchmark evidence for shared CI runners.

The benchmark programs' native release builds (Crank, crank --release)
and their C ports run under Cachegrind with a fixed simulated cache, so the
numbers do not depend on the runner's CPU or its neighbours:

    python3 scripts/bench_cachegrind.py build --tree BASE_TREE --out base
    python3 scripts/bench_cachegrind.py build --tree . --out candidate
    python3 scripts/bench_cachegrind.py cachegrind --base base --candidate candidate --out report
    python3 scripts/bench_cachegrind.py timing --base base --candidate candidate --out report

build imports benchmark_programs from the given tree, so each arm uses its own
compiler, inputs and C port, and checks every binary's output once.
cachegrind writes report/cachegrind.{json,md} plus cg_annotate per-function
totals (and a base/candidate diff) for every run. timing alternates base and
candidate binaries (ABBA) and reports the median of per-pair ratios with a
bootstrap 95% interval; on a shared runner that is direction only. See
docs/guides/bench-measurement.md.
"""

import argparse
from fractions import Fraction
import importlib
import json
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = ('expressions', 'packets', 'nbody', 'binary-trees', 'word-count', 'kv')
KEYS = ('crank', 'c')
# Only our builds are gated; the C port is a control and is never gated.
GATED_KEYS = ('crank',)
# Owner decision: any gated program whose executed instruction count (Ir) rises
# by more than 0.1% against base fails the job. Cache misses and branch
# mispredicts are reported only: they follow the simulated model, not the code.
MAX_INSTRUCTION_INCREASE = 0.001
# The owner's starter bar (docs/status/completeness.md section 5): the Crank release
# build of a workload named here may execute at most this many times the instructions
# of its own C port, both counted on the candidate. Other workloads are report only.
MAX_C_RATIO = {'kv': Fraction(5, 4)}
# A rise the owner accepts, tied to one base commit; the limit itself stays.
ACCEPTED = 'benchmarks/cachegrind/accepted.txt'
ACCEPTED_LINE = re.compile(r'(\d+(?:\.\d+)?)% \[([^\s/\]]+)/([^\s/\]]+) ([0-9a-f]{40})\] (\S.*)')
# Fixed simulated caches: results must not follow the host CPU.
CACHES = ('--I1=32768,8,64', '--D1=32768,8,64', '--LL=8388608,16,64')
SEED = 173205
# A timing sample shorter than this is repeated inside the sample so it spans
# many ticks of a coarse VM clock (GitHub's Hyper-V runners tick at 64 Hz).
MIN_SAMPLE_MS = 50.0
MAX_REPEATS = 64


def release_command(commands, dest):
    """Use the base tree's own native release flags, even before the label change."""
    if 'crank' in commands:
        return commands['crank']
    # Previous harnesses used a different key and output directory. Select
    # by compiler options so no particular historical label is required.
    matches = [args for args in commands.values() if '--release' in args and '--target' in args
               and args[args.index('--target') + 1] == 'native']
    if len(matches) != 1 or '-o' not in matches[0]:
        raise SystemExit('Expected one native Crank release build in the base harness')
    release = list(matches[0])
    release[release.index('-o') + 1] = str(dest / 'crank')
    return release


def build(args):
    tree = args.tree.resolve()
    sys.path.insert(0, str(tree))
    # The tree's own harness, compiler and ports; before the packages it lay in the root.
    if (tree / 'tools' / 'bench').is_dir():
        from tools.bench import benchmark_programs as bp
    else:
        bp = importlib.import_module('benchmark_programs')
    tools = {'clang': shutil.which('clang'), 'rustc': None, 'go': None, 'zig': None, 'node': None}
    if not tools['clang']:
        raise SystemExit('clang is required')
    out = args.out.resolve()
    manifest = {'tree': str(tree), 'size': args.size, 'workloads': {}}
    for workload in args.workloads:
        if workload not in bp.GENERATORS:  # a base tree from before the workload
            print(f'skipped {workload}: not in {tree}', flush=True)
            continue
        case = next(c for c in bp.GENERATORS[workload]() if c.name == args.size)
        dest = out / workload
        commands = bp.build_commands(workload, dest, tools)
        commands['crank'] = release_command(commands, dest)
        for key in KEYS:
            (dest / key).mkdir(parents=True, exist_ok=True)
            made = subprocess.run(commands[key], cwd=tree, capture_output=True, text=True)
            if made.returncode:
                raise SystemExit(f'{workload}/{key}: build failed\n{made.stdout}{made.stderr}')
        (dest / 'input').write_bytes(case.data)
        entry = {'status': case.status, 'stdout': case.stdout.decode('ascii'), 'input_bytes': len(case.data)}
        # Older trees have cases without arguments and files.
        if getattr(case, 'args', ()):
            entry['args'] = list(case.args)
        for name, content in getattr(case, 'files', ()):
            (dest / 'files').mkdir(exist_ok=True)
            (dest / 'files' / name).write_bytes(content)
            entry.setdefault('files', []).append(name)
        for key in KEYS:
            with staged(dest, entry) as cwd, open(dest / 'input', 'rb') as stdin:
                run = subprocess.run([dest / key / 'program', *entry.get('args', ())], cwd=cwd, stdin=stdin,
                                     capture_output=True, timeout=120)
            if (run.returncode, run.stdout) != (case.status, case.stdout):
                raise SystemExit(f'{workload}/{key}: wrong output for the {args.size} input')
        manifest['workloads'][workload] = entry
        print(f'built {workload} ({args.size}, {len(case.data)} input bytes)', flush=True)
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')


class staged:
    """The working directory of one run: None, or a new folder with the files of the workload."""

    def __init__(self, dest, entry):
        self.dest, self.names, self.folder = dest, entry.get('files', ()), None

    def __enter__(self):
        if not self.names:
            return None
        self.folder = tempfile.TemporaryDirectory()
        for name in self.names:
            shutil.copyfile(self.dest / 'files' / name, Path(self.folder.name) / name)
        return self.folder.name

    def __exit__(self, *_):
        if self.folder:
            self.folder.cleanup()


def load(root):
    return json.loads((root / 'manifest.json').read_text())


def parse_cachegrind(path):
    events = summary = None
    for line in path.read_text().splitlines():
        if line.startswith('events:'):
            events = line.split()[1:]
        elif line.startswith('summary:'):
            summary = [int(v) for v in line.split()[1:]]
    if not events or not summary:
        raise ValueError(f'{path}: no events/summary lines')
    raw = dict(zip(events, summary))
    get = lambda *names: sum(raw.get(n, 0) for n in names)
    return {'instructions': get('Ir'),
            'd1_misses': get('D1mr', 'D1mw'),
            'll_misses': get('ILmr', 'DLmr', 'DLmw'),
            'branch_mispredicts': get('Bcm', 'Bim'),
            'raw': raw}


def accepted_rises(text, base_commit):
    """{(workload, key): (highest rise, line)} that the ACCEPTED text allows over base_commit.

    A line for another commit has no effect, so it ends with the merge that it
    was written for. A malformed line is an error whatever its commit.
    """
    accepted = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        found = ACCEPTED_LINE.fullmatch(line.rstrip())
        if not found or not Fraction(found[1]):
            raise SystemExit(f'{ACCEPTED}: expected "PERCENT% [PROGRAM/BUILD BASE] reason" with a positive '
                             f'percent and the full hash of the base commit, got: {line!r}')
        percent, workload, key, commit, _ = found.groups()
        if workload not in WORKLOADS or key not in GATED_KEYS:
            raise SystemExit(f'{ACCEPTED}: {workload}/{key} is not a gated program, got: {line!r}')
        if commit != base_commit:
            continue
        if (workload, key) in accepted:
            raise SystemExit(f'{ACCEPTED}: a second line for {workload}/{key} and this base: {line!r}')
        accepted[workload, key] = Fraction(percent) / 100, line.rstrip()
    return accepted


def gate(results, max_increase=MAX_INSTRUCTION_INCREASE, keys=GATED_KEYS, accepted=None):
    """Rows whose candidate instruction count exceeds base by more than max_increase.

    results maps workload -> key -> {'base': metrics, 'candidate': metrics}.
    Exactly max_increase is allowed; a base of zero fails on any instruction.
    accepted, from accepted_rises(), raises the limit of the rows it names.
    """
    accepted = accepted or {}
    offenders = []
    for workload, builds in results.items():
        for key in keys:
            if key not in builds:
                continue
            base = builds[key]['base']['instructions']
            candidate = builds[key]['candidate']['instructions']
            limit = Fraction(str(max_increase))  # exact at the edge
            if (workload, key) in accepted:
                limit = max(limit, accepted[workload, key][0])
            if candidate > base * (1 + limit):
                offenders.append((workload, key, base, candidate))
    return offenders


def gate_message(offenders, max_increase=MAX_INSTRUCTION_INCREASE):
    lines = [f'Cachegrind gate: instruction count rose by more than {max_increase:.1%} against base '
             f'in {len(offenders)} program(s):']
    for workload, key, base, candidate in offenders:
        lines.append(f'  {workload}/{key}: {base:,} -> {candidate:,} '
                     f'({(ratio(base, candidate) - 1):+.3%})')
    return '\n'.join(lines)


def against_c(results, limits=MAX_C_RATIO):
    """Rows (workload, crank, c, ratio, limit or None, failed) of the candidate builds against their C ports.

    results maps workload -> key -> {'base': metrics, 'candidate': metrics}.
    crank > c * limit fails, compared exactly; a workload without a limit never fails.
    """
    rows = []
    for workload, builds in results.items():
        if 'crank' not in builds or 'c' not in builds:
            continue
        crank = builds['crank']['candidate']['instructions']
        c = builds['c']['candidate']['instructions']
        limit = limits.get(workload)
        rows.append((workload, crank, c, ratio(c, crank), limit, limit is not None and crank > c * limit))
    return rows


def against_c_message(rows):
    failed = [row for row in rows if row[5]]
    lines = [f'Cachegrind gate: the Crank release build executed more than its limit times the '
             f'instructions of its C port in {len(failed)} program(s):']
    for workload, crank, c, measured, limit, _ in failed:
        lines.append(f'  {workload}: {crank:,} against {c:,} ({measured:.4f}x, limit {float(limit):.2f}x)')
    return '\n'.join(lines)


def run_cachegrind(root, workload, key, expected, out):
    out.mkdir(parents=True, exist_ok=True)
    data = out / f'{workload}.{key}.cachegrind.out'
    program = root / workload / key / 'program'
    # Not a pipe: its reads, and so the count, vary.
    with staged(root / workload, expected) as cwd, open(root / workload / 'input', 'rb') as stdin:
        run = subprocess.run(['valgrind', '--tool=cachegrind', '--cache-sim=yes', '--branch-sim=yes', *CACHES,
                              f'--cachegrind-out-file={data}', str(program), *expected.get('args', ())],
                             cwd=cwd, stdin=stdin, capture_output=True, timeout=3600)
    if (run.returncode, run.stdout.decode('ascii', 'replace')) != (expected['status'], expected['stdout']):
        raise SystemExit(f'{workload}/{key} under cachegrind: wrong output\n{run.stderr.decode()[-2000:]}')
    annotate = subprocess.run(['cg_annotate', str(data)], capture_output=True, text=True)
    (out / f'{workload}.{key}.annotate.txt').write_text(annotate.stdout + annotate.stderr)
    return data, parse_cachegrind(data)


def ratio(base, candidate):
    return candidate / base if base else (1.0 if candidate == base else float('inf'))


def cachegrind(args):
    accepted = accepted_rises((ROOT / ACCEPTED).read_text(), args.base_commit)
    base, candidate = load(args.base), load(args.candidate)
    metrics = ('instructions', 'd1_misses', 'll_misses', 'branch_mispredicts')
    rows, report = [], {'caches': CACHES, 'size': candidate['size'], 'results': {}}
    for workload in candidate['workloads']:
        if workload not in base['workloads']:
            continue
        for key in KEYS:
            files, result = {}, {}
            for arm, root, manifest in (('base', args.base, base), ('candidate', args.candidate, candidate)):
                files[arm], result[arm] = run_cachegrind(root, workload, key, manifest['workloads'][workload],
                                                         args.out / arm)
            diff = subprocess.run(['cg_annotate', '--diff', str(files['base']), str(files['candidate'])],
                                  capture_output=True, text=True)
            (args.out / f'{workload}.{key}.annotate-diff.txt').write_text(diff.stdout + diff.stderr)
            report['results'].setdefault(workload, {})[key] = result
            rows.append((workload, key, *(f"{result['base'][m]:,} -> {result['candidate'][m]:,} "
                                          f"({ratio(result['base'][m], result['candidate'][m]):.4f}x)"
                                          for m in metrics)))
            print(f'cachegrind {workload}/{key} done', flush=True)
    lines = ['## Cachegrind: base -> candidate (deterministic)', '',
             f"Input size {candidate['size']}; simulated caches {' '.join(CACHES)}.", '',
             '| Program | Build | Instructions | D1 misses | LL misses | Branch mispredicts |',
             '| --- | --- | ---: | ---: | ---: | ---: |']
    lines += ['| ' + ' | '.join(row) + ' |' for row in rows]
    offenders = gate(report['results'], args.max_instruction_increase, accepted=accepted)
    lines += ['', f"Gate: Crank release instructions may rise at most {args.max_instruction_increase:.1%}; "
              'C ports are never gated against their base, and misses/mispredicts are report only. '
              + ('**FAILED**' if offenders else 'passed') + '.']
    if accepted:
        lines += ['', f'Rises accepted for this base ({ACCEPTED}):', '']
        for (workload, key), (_, line) in accepted.items():
            result = report['results'].get(workload, {}).get(key)
            measured = (f"{ratio(result['base']['instructions'], result['candidate']['instructions']) - 1:+.3%}"
                        if result else 'not measured')
            lines.append(f'- {line} (measured {measured})')
    if offenders:
        lines += ['', '```', gate_message(offenders, args.max_instruction_increase), '```']
    c_rows = against_c(report['results'])
    report['against_c'] = {workload: {'crank': crank, 'c': c, 'ratio': measured,
                                      'limit': float(limit) if limit is not None else None, 'failed': failed}
                           for workload, crank, c, measured, limit, failed in c_rows}
    c_failed = any(row[5] for row in c_rows)
    lines += ['', '## Cachegrind: candidate against its C port', '',
              '| Program | Crank instructions | C instructions | Crank / C | Limit |',
              '| --- | ---: | ---: | ---: | ---: |']
    lines += [f"| {workload} | {crank:,} | {c:,} | {measured:.4f}x | "
              + (f"{float(limit):.2f}x{' **FAILED**' if failed else ''}" if limit is not None else 'report only') + ' |'
              for workload, crank, c, measured, limit, failed in c_rows]
    if c_failed:
        lines += ['', '```', against_c_message(c_rows), '```']
    (args.out / 'cachegrind.json').write_text(json.dumps(report, indent=2) + '\n')
    (args.out / 'cachegrind.md').write_text('\n'.join(lines) + '\n')
    print('\n'.join(lines))
    if offenders or c_failed:
        raise SystemExit('\n'.join(([gate_message(offenders, args.max_instruction_increase)] if offenders else [])
                                   + ([against_c_message(c_rows)] if c_failed else [])))


def run_once(program, input_path, root=None, entry=None):
    """One run: (child CPU ms, wall ms). CPU is the child's user+sys from
    wait4's rusage, charged from the scheduler's nanosecond runtime, so it is
    not quantised by the VM's coarse clock tick the way short wall times are."""
    entry = entry or {}
    # The files are copied before the clock starts.
    with staged(root, entry) as cwd, open(input_path, 'rb') as stdin:
        start = time.perf_counter_ns()
        child = subprocess.Popen([program, *entry.get('args', ())], cwd=cwd, stdin=stdin, stdout=subprocess.DEVNULL)
        _, status, usage = os.wait4(child.pid, 0)
        wall = (time.perf_counter_ns() - start) / 1e6
    child.returncode = os.waitstatus_to_exitcode(status)
    return (usage.ru_utime + usage.ru_stime) * 1e3, wall


def timed(program, input_path, repeats=1, root=None, entry=None):
    """One timing sample: the program run `repeats` times back to back,
    returned as per-run (CPU ms, wall ms)."""
    cpu = wall = 0.0
    for _ in range(repeats):
        c, w = run_once(program, input_path, root, entry)
        cpu, wall = cpu + c, wall + w
    return cpu / repeats, wall / repeats


def repeats_for(programs, input_path, root=None, entry=None):
    """Runs per sample so one sample spans at least MIN_SAMPLE_MS of wall time
    (many 15.625 ms Hyper-V clock ticks); both arms use the same count."""
    slowest = max(statistics.median(timed(p, input_path, 1, root, entry)[1] for _ in range(3)) for p in programs)
    return max(1, min(MAX_REPEATS, math.ceil(MIN_SAMPLE_MS / max(slowest, 0.1))))


def bootstrap(ratios, rng, resamples=2000):
    medians = sorted(statistics.median(rng.choices(ratios, k=len(ratios))) for _ in range(resamples))
    return medians[int(0.025 * resamples)], medians[int(0.975 * resamples) - 1]


def timing(args):
    base, candidate = load(args.base), load(args.candidate)
    rng = random.Random(SEED)
    rows, report = [], {'pairs': args.pairs, 'label': 'direction only', 'results': {}}
    for workload in candidate['workloads']:
        if workload not in base['workloads']:
            continue
        data = args.candidate / workload / 'input'
        # Both arms run on the candidate's input, and so on its files.
        root, entry = args.candidate / workload, candidate['workloads'][workload]
        for key in KEYS:
            programs = {arm: root / workload / key / 'program'
                        for arm, root in (('base', args.base), ('candidate', args.candidate))}
            for arm in programs:  # warm the page cache
                timed(programs[arm], data, 1, root, entry)
            repeats = repeats_for(programs.values(), data, root, entry)
            samples = {measure: {'base': [], 'candidate': []} for measure in ('cpu', 'wall')}
            for pair in range(args.pairs):
                order = ('base', 'candidate') if pair % 2 == 0 else ('candidate', 'base')  # ABBA
                for arm in order:
                    cpu, wall = timed(programs[arm], data, repeats, root, entry)
                    samples['cpu'][arm].append(cpu)
                    samples['wall'][arm].append(wall)
            result = {'repeats_per_sample': repeats}
            for measure, arms in samples.items():
                ratios = [c / b for b, c in zip(arms['base'], arms['candidate']) if b > 0]
                low, high = bootstrap(ratios, rng) if ratios else (math.nan, math.nan)
                result[measure] = {'samples_ms': arms, 'median_ratio': statistics.median(ratios) if ratios else math.nan,
                                   'ci95': [low, high]}
            report['results'].setdefault(workload, {})[key] = result
            cpu, wall = result['cpu'], result['wall']
            rows.append((workload, key, str(repeats),
                         f"{statistics.median(cpu['samples_ms']['base']):.2f}",
                         f"{statistics.median(cpu['samples_ms']['candidate']):.2f}",
                         f"{cpu['median_ratio']:.3f}x", f"{cpu['ci95'][0]:.3f}-{cpu['ci95'][1]:.3f}",
                         f"{statistics.median(wall['samples_ms']['base']):.2f}",
                         f"{statistics.median(wall['samples_ms']['candidate']):.2f}",
                         f"{wall['median_ratio']:.3f}x"))
    (args.out / 'timing.json').write_text(json.dumps(report, indent=2) + '\n')
    lines = [f'## Paired timing: direction only ({args.pairs} ABBA pairs, shared runner)', '',
             'Timing on a shared VM is noisy. Read the ratio as a direction; the '
             'evidence is the Cachegrind table. The primary figure is child CPU time '
             '(user+sys from wait4); wall time is secondary. Times are per run; a '
             f'program faster than {MIN_SAMPLE_MS:.0f} ms runs Runs times inside each sample. '
             'The C port is a control: its ratio should straddle 1.', '',
             '| Program | Build | Runs | Base CPU ms | Candidate CPU ms | CPU ratio | CPU 95% CI '
             '| Base wall ms | Candidate wall ms | Wall ratio |',
             '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    lines += ['| ' + ' | '.join(row) + ' |' for row in rows]
    (args.out / 'timing.md').write_text('\n'.join(lines) + '\n')
    print('\n'.join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    b = sub.add_parser('build')
    b.add_argument('--tree', type=Path, required=True)
    b.add_argument('--out', type=Path, required=True)
    b.add_argument('--size', default='medium', choices=('small', 'medium', 'large'))
    b.add_argument('--workloads', nargs='+', default=list(WORKLOADS), choices=WORKLOADS)
    for name in ('cachegrind', 'timing'):
        p = sub.add_parser(name)
        p.add_argument('--base', type=Path, required=True)
        p.add_argument('--candidate', type=Path, required=True)
        p.add_argument('--out', type=Path, required=True)
        if name == 'timing':
            p.add_argument('--pairs', type=int, default=21)
        else:
            p.add_argument('--max-instruction-increase', type=float, default=MAX_INSTRUCTION_INCREASE,
                           help='fail when a Crank build executes more than this fraction above base '
                                '(default %(default)s, i.e. 0.1%%)')
            p.add_argument('--base-commit', metavar='HASH',
                           help=f'full hash of the base tree; only lines of {ACCEPTED} for it count')
    args = parser.parse_args()
    if args.command != 'build':
        args.out.mkdir(parents=True, exist_ok=True)
    {'build': build, 'cachegrind': cachegrind, 'timing': timing}[args.command](args)


if __name__ == '__main__':
    main()

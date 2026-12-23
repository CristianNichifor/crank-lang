#!/usr/bin/env python3
"""Compare an application's native release build with its C port on this machine.

    python3 tools/bench/benchmark_applications.py --sizes small medium --rounds 20

The inputs, expected output, build commands and checked runs come from
tools/bench/benchmark_programs.py; peak RSS from crank_lang/tooling/benchmark_rss.py;
instruction counts from crank_lang/tooling/native_instruction_profile.py.

Order of work, and what each part proves:

1. Inputs. The seeded generator runs here and again in a fresh interpreter with
   another hash seed. The digests of every input and of every expected output
   must agree, or the run stops.
2. Launch builds. Both programs are built once, untimed. Their bytes and
   hashes are recorded and are the binaries every later step runs.
3. Validation. Every case of the workload (the selected sizes and all edge
   cases) must give the exact status and stdout of the Python reference model.
4. Runtime. One size at a time: one unmeasured run of each program, then
   ROUNDS rounds. A round runs each program once, in an order that changes
   every round. A sample is a fresh process fed through a pipe, and each one
   is checked against the reference output. A round gives one paired ratio,
   candidate over base. The report has the median of each program, the median
   of the paired ratios and a seeded bootstrap interval of that median.
5. Peak RSS (Linux). Separate untimed runs under the wait4 collector.
6. Instructions (where perf_event_open allows). Separate untimed runs with
   stdin from a file. This is the number to compare between two trees.
7. Build time. Timed afterwards, full commands, into a folder of its own, so
   no build overlaps a runtime sample. Each rebuilt artifact is hashed.

Wall times on a shared or busy machine give a direction, not a result
(docs/guides/bench-measurement.md). Nothing here is a gate: the driver fails on
wrong output, changed inputs or malformed samples, never on a ratio.
"""
import argparse
from datetime import datetime, timezone
import functools
import json
import math
import os
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.tooling import benchmark_rss, native_instruction_profile
from tools.bench import benchmark_programs as bench

ROOT = bench.ROOT
# Workload name in benchmark_programs.py; each has a C port in benchmarks/programs.
APPLICATIONS = ('log-summary',)
CANDIDATE, BASE = 'unified-release', 'c'
ARMS = (CANDIDATE, BASE)
BOOTSTRAP = 2000
MIN_ROUNDS = 3


@functools.lru_cache(maxsize=None)
def generated(application):
    return tuple(bench.GENERATORS[application]())


def cases(application, sizes):
    """The cases to validate: the selected sizes and every edge case."""
    found = [case for case in generated(application) if case.name not in bench.SIZES or case.name in sizes]
    missing = set(sizes) - {case.name for case in found}
    if missing:
        raise ValueError(f'{application} has no size {sorted(missing)}')
    return found


def input_digests(selected):
    return {case.name: {'input_sha256': bench.digest(case.data), 'expected_stdout_sha256': bench.digest(case.stdout),
                        'expected_status': case.status} for case in selected}


def fresh_digests_command(application, sizes):
    return [sys.executable, str(Path(__file__).resolve()), '--print-digests',
            '--application', application, '--sizes', *sizes]


def start_fresh_digests(application, sizes):
    """Generate the same cases in another interpreter whose str hashes differ from this one's."""
    seed = '1' if os.environ.get('PYTHONHASHSEED') == '0' else '0'
    return subprocess.Popen(fresh_digests_command(application, sizes), cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env={**os.environ, 'PYTHONHASHSEED': seed})


def verify_inputs(here, fresh):
    """Both generations must name the same cases with the same bytes."""
    if here != fresh:
        changed = sorted(name for name in here.keys() | fresh.keys() if here.get(name) != fresh.get(name))
        raise ValueError(f'inputs are not deterministic: {changed} differ between two generations')


def tools():
    found = {name: None for name in ('clang', 'rustc', 'go', 'node', 'zig')}
    found['clang'] = shutil.which('clang')
    if not found['clang']:
        raise RuntimeError('clang is required')
    return found


def build(application, dest, found, timeout=600):
    """Build both programs into DEST; {arm: command}."""
    commands = {arm: args for arm, args in bench.build_commands(application, dest, found).items() if arm in ARMS}
    for arm in ARMS:
        (dest / arm).mkdir(parents=True, exist_ok=True)
        bench.command(commands[arm], timeout=timeout)
    return commands


def validate(dest, selected, found):
    """Every case on both programs against the reference output; the number of checks."""
    for case in selected:
        for arm in ARMS:
            bench.execute(dest, arm, case, found)
    return len(selected) * len(ARMS)


def paired(base, candidate, seed):
    """Per-round candidate/base ratios, their median and a seeded bootstrap 95% interval of it."""
    if len(base) != len(candidate) or not base:
        raise ValueError(f'paired samples need equal, nonzero counts, got {len(base)} and {len(candidate)}')
    ratios = [c / b for b, c in zip(base, candidate)]
    rng = random.Random(seed)
    medians = sorted(statistics.median(rng.choices(ratios, k=len(ratios))) for _ in range(BOOTSTRAP))
    return {'ratios': ratios, 'median_ratio': statistics.median(ratios),
            'interval95': [medians[int(BOOTSTRAP * 0.025)], medians[int(BOOTSTRAP * 0.975) - 1]],
            'min_ratio': min(ratios), 'max_ratio': max(ratios),
            'candidate_faster_rounds': sum(ratio < 1 for ratio in ratios)}


def runtime(dest, case, found, rounds, seed):
    """ROUNDS checked pairs of fresh processes on one case, after one unmeasured run of each program."""
    for arm in ARMS:
        bench.execute(dest, arm, case, found)
    samples, orders = {arm: [] for arm in ARMS}, []
    for order in bench.round_orders(ARMS, rounds, seed):
        orders.append(list(order))
        for arm in order:
            # execute() raises unless status and stdout are exactly the reference's.
            _, times = bench.execute(dest, arm, case, found)
            samples[arm].append(times['process_ms'])
    return {'rounds': rounds, 'orders': orders,
            'first_runs': {arm: sum(order[0] == arm for order in orders) for arm in ARMS},
            **{arm: bench.summarize(samples[arm]) for arm in ARMS},
            'paired': paired(samples[BASE], samples[CANDIDATE], seed)}


def check_samples(record):
    """A runtime record is complete: every round has one finite, positive sample of each program."""
    rounds = record['rounds']
    if len(record['orders']) != rounds or any(sorted(order) != sorted(ARMS) for order in record['orders']):
        raise ValueError('every round must run each program once')
    for arm in ARMS:
        values = record[arm]['samples_ms']
        if len(values) != rounds:
            raise ValueError(f'{arm}: {len(values)} samples for {rounds} rounds')
        if not all(math.isfinite(value) and value > 0 for value in values):
            raise ValueError(f'{arm}: a sample is not a positive time')
        if record[arm]['median_ms'] != statistics.median(values):
            raise ValueError(f'{arm}: median does not match its samples')
    ratios = record['paired']['ratios']
    expected = [c / b for b, c in zip(record[BASE]['samples_ms'], record[CANDIDATE]['samples_ms'])]
    if ratios != expected or record['paired']['median_ratio'] != statistics.median(expected):
        raise ValueError('paired ratios do not match the samples of their rounds')


def peak_rss(dest, case, samples):
    """Peak resident memory of whole checked runs, in KiB; None where the collector cannot run."""
    if not sys.platform.startswith('linux'):
        return None
    found = {}
    for arm in ARMS:
        values = []
        for _ in range(samples):
            run = benchmark_rss.run_with_peak_rss([bench.artifact(dest, arm)], input=case.data, cwd=ROOT, timeout=30)
            bench.check_outcome(case, run.returncode, run.stdout, arm)
            values.append(run.peak_rss_kib)
        found[arm] = {'median_kib': statistics.median(values), 'samples_kib': values}
    found['ratio'] = found[CANDIDATE]['median_kib'] / found[BASE]['median_kib'] if found[BASE]['median_kib'] else None
    return found


def instructions(dest, case, samples):
    """User-space instructions of whole checked runs; {'unavailable': reason} without perf_event_open."""
    ok, reason = native_instruction_profile.available()
    if not ok:
        return {'unavailable': reason}
    found = {}
    for arm in ARMS:
        values = []
        for _ in range(samples):
            run = native_instruction_profile.count(bench.artifact(dest, arm), case.data, cwd=ROOT)
            bench.check_outcome(case, run['status'], run['stdout'], arm)
            values.append(run['instructions'])
        found[arm] = {'median': statistics.median(values), 'samples': values}
    found['ratio'] = found[CANDIDATE]['median'] / found[BASE]['median']
    return found


def build_times(application, dest, found, samples, seed):
    """Full build commands, timed apart from every run, in a folder that holds no measured binary."""
    commands = {arm: args for arm, args in bench.build_commands(application, dest, found).items() if arm in ARMS}
    times, hashes = {arm: [] for arm in ARMS}, {arm: [] for arm in ARMS}
    for arm in ARMS:
        (dest / arm).mkdir(parents=True, exist_ok=True)
    for order in bench.round_orders(ARMS, samples, seed):
        for arm in order:
            times[arm].append(bench.measure(lambda: bench.command(commands[arm], timeout=600), 1)['samples_ms'][0])
            hashes[arm].append(bench.digest(bench.artifact(dest, arm).read_bytes()))
    return {arm: {**bench.summarize(times[arm]), 'command': [str(part) for part in commands[arm]],
                  'artifact_sha256': hashes[arm], 'same_artifact_every_build': len(set(hashes[arm])) == 1}
            for arm in ARMS}


def table(report):
    load = report['system_load_start']
    load = 'unknown' if load is None else ', '.join(f'{value:.1f}' for value in load)
    lines = [f"# {report['application']}: Crank release build against its C port", '',
             f"Head {report['system']['git_head'][:8]}, {report['system']['cpu']}, load average at start "
             f"{load}. Wall times give a direction only.", '',
             '| Size | Input bytes | Rounds | Crank ms | C ms | Paired ratio | 95% interval | Crank RSS KiB | C RSS KiB '
             '| Instruction ratio |', '| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |']
    for size, record in report['runtime'].items():
        rss, counts = report['peak_rss'][size], report['instructions'][size]
        low, high = record['paired']['interval95']
        lines.append(
            f"| {size} | {report['inputs'][size]['bytes']} | {record['rounds']} | {record[CANDIDATE]['median_ms']:.3f} "
            f"| {record[BASE]['median_ms']:.3f} | {record['paired']['median_ratio']:.3f} | {low:.3f} to {high:.3f} "
            f"| {rss[CANDIDATE]['median_kib'] if rss else 'n/a'} | {rss[BASE]['median_kib'] if rss else 'n/a'} "
            f"| {'n/a' if 'unavailable' in counts else format(counts['ratio'], '.4f')} |")
    lines += ['', '| Build | Median ms | Samples | Same artifact every build |', '| --- | ---: | ---: | --- |']
    for arm, name in ((CANDIDATE, 'Crank'), (BASE, 'C')):
        entry = report['build'][arm]
        lines.append(f"| {name} | {entry['median_ms']:.0f} | {len(entry['samples_ms'])} "
                     f"| {'yes' if entry['same_artifact_every_build'] else 'no'} |")
    return '\n'.join(lines) + '\n'


def run(application, dest, sizes, rounds, build_samples, rss_samples, instruction_samples):
    found = tools()
    dest.mkdir(parents=True, exist_ok=True)
    fresh = start_fresh_digests(application, sizes)
    selected = cases(application, sizes)
    digests = input_digests(selected)
    out, err = fresh.communicate()
    if fresh.returncode:
        raise RuntimeError(f'fresh generation failed: {err.decode(errors="replace")}')
    verify_inputs(digests, json.loads(out))
    if sys.platform.startswith('linux'):
        benchmark_rss.prepare_collector()  # compiled before any timer starts
    sources = [*bench.source_path(application).parent.glob('*.crk'),
               ROOT / 'benchmarks/programs' / application / 'main.c', Path(__file__).resolve(),
               ROOT / 'tools/bench/benchmark_programs.py', ROOT / 'runtime/c/c_runtime.h']
    report = {
        'application': application, 'arms': {'candidate': CANDIDATE, 'base': BASE}, 'seed': bench.SEED,
        'utc_start': datetime.now(timezone.utc).isoformat(), 'system': bench.system_info(found),
        'system_load_start': list(os.getloadavg()) if hasattr(os, 'getloadavg') else None,
        'inputs': {case.name: case.metadata() for case in selected if case.name in sizes},
        'input_digests': digests, 'inputs_reproduced_in_fresh_interpreter': True,
        'source_sha256': bench.file_hashes(sources),
        'methodology': {
            'runtime': 'Fresh process per sample, input through a pipe, stdout captured. Includes startup, reading, '
                       'computation, formatting and exit. One unmeasured run of each program per size. Every sample '
                       'is checked against the reference status and stdout.',
            'pairing': 'A round runs each program once; the order changes every round. Ratio of a round is candidate '
                       'ms over base ms. The interval is a bootstrap of the median ratio seeded from the workload seed.',
            'peak_rss': f'{benchmark_rss.METHOD}: whole-process ru_maxrss in KiB, separate untimed runs, stdin from a file.',
            'instructions': 'User-space instructions from exec to exit (tools/icount.c), separate untimed runs, stdin '
                            'from a file.',
            'build': 'Full build commands after all runtime samples, into build-timing/. The Crank command includes the '
                     'Python compiler and Clang; the C command is one Clang invocation. Caches are not cleared.',
        },
    }
    commands = build(application, dest, found)
    report['launch_commands'] = {arm: [str(part) for part in args] for arm, args in commands.items()}
    report['artifacts'] = bench.artifact_inventory(dest, commands)
    report['validation'] = {'cases': [case.name for case in selected], 'checks': validate(dest, selected, found)}
    report['runtime'], report['peak_rss'], report['instructions'] = {}, {}, {}
    for case in selected:
        if case.name not in sizes:
            continue
        record = runtime(dest, case, found, rounds, f'{bench.SEED}/{application}/{case.name}')
        check_samples(record)
        report['runtime'][case.name] = record
    for case in selected:
        if case.name in sizes:
            report['peak_rss'][case.name] = peak_rss(dest, case, rss_samples)
            report['instructions'][case.name] = instructions(dest, case, instruction_samples)
    if bench.artifact_inventory(dest, commands) != report['artifacts']:
        raise ValueError('a measured binary changed during the run')
    report['build'] = build_times(application, dest / 'build-timing', found, build_samples,
                                  f'{bench.SEED}/{application}/build')
    report['system_load_end'] = list(os.getloadavg()) if hasattr(os, 'getloadavg') else None
    report['utc_end'] = datetime.now(timezone.utc).isoformat()
    bench.write_json(dest / 'report.json', report)
    (dest / 'report.md').write_text(table(report))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--application', choices=APPLICATIONS, default=APPLICATIONS[0])
    parser.add_argument('--sizes', nargs='+', choices=bench.SIZES, default=['small', 'medium'])
    parser.add_argument('--rounds', type=int, default=20,
                        help='pairs per size; an even count runs each program first equally often')
    parser.add_argument('--build-samples', type=int, default=3)
    parser.add_argument('--rss-samples', type=int, default=3)
    parser.add_argument('--instruction-samples', type=int, default=3)
    parser.add_argument('--output', type=Path, default=None,
                        help='folder for report.json, report.md and the binaries; default outputs/application-benchmarks/NAME')
    parser.add_argument('--print-digests', action='store_true', help=argparse.SUPPRESS)
    opts = parser.parse_args(argv)
    sizes = tuple(dict.fromkeys(opts.sizes))
    if opts.print_digests:
        print(json.dumps(input_digests(cases(opts.application, sizes))))
        return 0
    if opts.rounds < MIN_ROUNDS:
        parser.error(f'--rounds must be at least {MIN_ROUNDS}')
    for name in ('build_samples', 'rss_samples', 'instruction_samples'):
        if getattr(opts, name) < 1:
            parser.error(f'--{name.replace("_", "-")} must be at least 1')
    dest = (opts.output or ROOT / 'outputs/application-benchmarks' / opts.application).resolve()
    report = run(opts.application, dest, sizes, opts.rounds, opts.build_samples, opts.rss_samples,
                 opts.instruction_samples)
    print(table(report), end='')
    print(dest / 'report.json')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

#!/usr/bin/env python3
"""One fixed, warmed regular-file workload, with interleaved process timings."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CHUNK = 262144
PAIRS = 128
OPT_IN = ('import crank; from crank_lang.backends.c import backend; '
          'backend.TASK_FILE_PAIR_EXPERIMENT=True; crank.main()')


def run(command, cwd=ROOT, timeout=120):
    result = subprocess.run([str(x) for x in command], cwd=cwd, capture_output=True,
                            text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f'{command}: {result.stdout}{result.stderr}')
    return result


def data(folder):
    """Independent oracle: each chunk uses three changing, nonzero markers."""
    expected = 0
    inputs = {}
    for name, seed, weight in (('left', 17, 1), ('right', 109, 3)):
        digest = hashlib.sha256()
        with (folder / name).open('wb') as file:
            for round in range(PAIRS):
                values = [(seed + round * 3 + offset * 31) % 255 + 1 for offset in range(3)]
                chunk = bytearray([values[0]]) * CHUNK
                chunk[CHUNK // 2], chunk[-1] = values[1:]
                expected += (round + 1) * weight * sum(values)
                file.write(chunk)
                digest.update(chunk)
        inputs[name] = {'bytes': CHUNK * PAIRS, 'sha256': digest.hexdigest()}
    return f'{2 * CHUNK * PAIRS} {expected}\n', inputs


def build(folder):
    commands = {}
    binaries = {}
    for name, prefix in (('crank-sequential', [sys.executable, ROOT / 'crank']),
                         ('crank-guarded', [sys.executable, '-c', OPT_IN])):
        dest = folder / name
        commands[name] = [*prefix, 'build', HERE / 'main.crk', '--target', 'native',
                          '--native-artifact', 'exe', '--release', '--threads', '2', '-o', dest]
        run(commands[name])
        binaries[name] = dest / 'program'
        source = (dest / 'module.c').read_text(encoding='utf-8')
        if ('uni_task_file_pair(' in source) != (name == 'crank-guarded'):
            raise AssertionError(f'Unexpected guarded lowering for {name}')
    binaries['c-sequential'] = folder / 'c-sequential'
    commands['c-sequential'] = ['clang', '-std=c11', '-O3', '-g', HERE / 'main.c', '-o', binaries['c-sequential']]
    run(commands['c-sequential'])
    return binaries, {name: [str(x) for x in command] for name, command in commands.items()}


def check(result, expected):
    if result.returncode or result.stdout != expected:
        raise AssertionError(f'Expected {expected!r}, got {result.returncode}: {result.stdout}{result.stderr}')


def worker_observation(folder, expected, *, source=None, output=None):
    # Count actual read calls on a worker under identical scheduling, in a
    # separate untimed native binary. No barrier or forced worker participation.
    if source is None:
        source = (folder / 'crank-guarded/module.c').read_text(encoding='utf-8')
    if output is None:
        output = folder
    substitutions = (
        ('static int uni_file_read_some(',
         'static pthread_t trace_caller;\nstatic unsigned trace_worker_reads, trace_pairs;\nstatic int uni_file_read_some('),
        ('uni_u64 capacity) {\n    int got=uni_file_input(file,',
         'uni_u64 capacity) {\n    if (uni_running && !pthread_equal(pthread_self(),trace_caller)) '
         '__atomic_fetch_add(&trace_worker_reads,1,__ATOMIC_RELAXED);\n    int got=uni_file_input(file,'),
        ('uni_task *pair[2]={first,second};', 'trace_caller=pthread_self();\n    uni_task *pair[2]={first,second};'),
        ('uni_task_group(pair,2,executor);', 'uni_task_group(pair,2,executor);\n'
         f'    if (++trace_pairs=={PAIRS}) fprintf(stderr,"worker reads %u\\n",trace_worker_reads);'),
    )
    for old, new in substitutions:
        if source.count(old) != 1:
            raise AssertionError(f'Cannot locate instrumentation point {old!r}')
        source = source.replace(old, new)
    traced = output / 'traced.c'
    binary = output / 'traced'
    traced.write_text(source, encoding='utf-8')
    run(['clang', '-std=c11', '-O3', '-DUNI_THREADS=2', '-pthread', traced, '-lm', '-o', binary])
    result = run([binary], cwd=folder)
    check(result, expected)
    worker_reads = [int(line.split()[-1]) for line in result.stderr.splitlines() if line.startswith('worker reads ')]
    if len(worker_reads) != 1:
        raise AssertionError(f'Expected {PAIRS} dispatches in the traced run')
    return {'pairs': PAIRS, 'worker_reads': worker_reads[0]}


def native_instruction_counts(binaries, folder, expected, orders):
    # Reuse the repository counter. Its perf_event_attr.inherit=1 counts the
    # worker threads as well as the caller, excluding kernel and hypervisor.
    sys.path.insert(0, str(ROOT))
    try:
        from crank_lang.tooling import native_instruction_profile as profile
    finally:
        sys.path.pop(0)
    available, reason = profile.available()
    if not available:
        return {'unavailable': reason}
    observations = {name: [] for name in binaries}
    for order in orders:
        for name in order:
            counted = profile.count(binaries[name], cwd=folder)
            if counted.pop('stdout') != expected.encode() or counted['status']:
                raise AssertionError(f'Counted program {name} did not match the output oracle')
            if not counted['instructions']:
                return {'unavailable': 'perf_event_open counted zero instructions'}
            observations[name].append(counted)
    counts = {name: [result['instructions'] for result in rows] for name, rows in observations.items()}
    return {'method': 'perf_event_open, user space, inherited threads', 'observations': observations,
            'summary': {name: summary(values) for name, values in counts.items()},
            'paired_median_ratios': ratios(counts), 'guarded_vs_crank_sequential': guarded_ratio(counts)}


def instructions(binaries, folder, expected, orders):
    perf_result = {'unavailable': 'perf_event_open requires Linux'}
    if sys.platform == 'linux':
        perf_result = native_instruction_counts(binaries, folder, expected, orders)
        if 'unavailable' not in perf_result:
            return perf_result
    if not shutil.which('valgrind'):
        return {**perf_result, 'alternative': 'valgrind is not installed'}
    result = {}
    for name, binary in binaries.items():
        result[name] = cachegrind_count(binary, folder, expected, folder / f'{name}.cachegrind')
    return {'cachegrind_Ir': result, 'perf_event_open_unavailable': perf_result['unavailable']}


def cachegrind_count(binary, folder, expected, cachegrind):
    counted = run(['valgrind', '--tool=cachegrind', f'--cachegrind-out-file={cachegrind}', binary], cwd=folder)
    check(counted, expected)
    lines = cachegrind.read_text().splitlines()
    events = next(line.split()[1:] for line in lines if line.startswith('events:'))
    counts = next(line.split()[1:] for line in lines if line.startswith('summary:'))
    return int(counts[events.index('Ir')])


def summary(values):
    return {'median': statistics.median(values), 'min': min(values), 'max': max(values),
            'stdev': statistics.stdev(values)}


def ratios(values):
    return {name: statistics.median(a / b for a, b in zip(values[name], values['c-sequential']))
            for name in ('crank-sequential', 'crank-guarded')}


def guarded_ratio(values):
    return statistics.median(a / b for a, b in zip(values['crank-guarded'], values['crank-sequential']))


def machine():
    info = dict(platform.uname()._asdict())
    info['logical_cpus'] = os.cpu_count()
    if sys.platform == 'linux':
        lines = Path('/proc/cpuinfo').read_text().splitlines()
        info['cpu_model'] = next((line.split(':', 1)[1].strip() for line in lines
                                  if line.startswith('model name')), platform.processor())
        info['affinity'] = sorted(os.sched_getaffinity(0))
    else:
        info['cpu_model'] = run(['sysctl', '-n', 'machdep.cpu.brand_string']).stdout.strip()
    return info


def measure(folder, samples):
    expected, inputs = data(folder)
    binaries, commands = build(folder)
    for binary in binaries.values():
        check(run([binary], cwd=folder), expected)  # warm and validate
    workers = worker_observation(folder, expected)
    timings = {name: [] for name in binaries}
    orders = []
    rng = random.Random(2026)
    for _ in range(samples):
        order = list(binaries)
        rng.shuffle(order)
        orders.append(order)
        for name in order:
            start = time.perf_counter_ns()
            result = subprocess.run([str(binaries[name])], cwd=folder, capture_output=True,
                                    text=True, timeout=60)
            elapsed = time.perf_counter_ns() - start
            check(result, expected)
            timings[name].append(elapsed)
    report = {
        'machine': machine(),
        'source_sha256': {name: hashlib.sha256((HERE / name).read_bytes()).hexdigest()
                          for name in ('main.crk', 'main.c', 'run.py')},
        'binary_sha256': {name: hashlib.sha256(binary.read_bytes()).hexdigest()
                          for name, binary in binaries.items()},
        'clang': run(['clang', '--version']).stdout,
        'python': sys.version,
        'expected_stdout': expected,
        'inputs': inputs,
        'commands': commands,
        'untimed_worker_observation': workers,
        'sample_order': orders,
        'wall_ns': timings,
        'summary_ns': {name: summary(values) for name, values in timings.items()},
        'paired_median_ratios': ratios(timings),
        'guarded_vs_crank_sequential': guarded_ratio(timings),
        'instructions': instructions(binaries, folder, expected, orders),
    }
    (folder / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    counter_summary = {key: value for key, value in report['instructions'].items() if key != 'observations'}
    print(json.dumps({**{key: report[key] for key in ('expected_stdout', 'summary_ns', 'paired_median_ratios',
                                                      'guarded_vs_crank_sequential')},
                      'instructions': counter_summary}, indent=2))
    print(f'Worker reads in untimed observation: {workers["worker_reads"]}/{PAIRS}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs/paired-file-read')
    parser.add_argument('--samples', type=int, default=7)
    args = parser.parse_args()
    if args.samples < 2:
        parser.error('at least two samples are needed for variation')
    if sys.platform not in ('linux', 'darwin'):
        parser.error('the experimental native file guard supports Linux and macOS')
    folder = args.output.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    measure(folder, args.samples)


if __name__ == '__main__':
    main()

"""Hosted, paired compiler measurements for the opt-in Wasm pruning trial."""
import argparse
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from crank_lang.backends.direct_wasm import wasm_code
from tools.bench import bench_changed, benchmark_programs as programs, wasm_budgets
from tools.bench.profile_wasm_applications import PARENT_WORKLOADS
from tools.profiling.wasm_pruning_profile import compact_calls


ARMS = ('control', 'compact')
MODES = ('plain', 'trap_reports')
PAIRS = 4


def worker(name, mode, arm):
    """One build per Linux process. Never install the rewrite work observer."""
    import resource
    if name not in PARENT_WORKLOADS or mode not in MODES or arm not in ARMS:
        raise ValueError('Unknown pruning comparison')
    source = programs.source_path(name)
    wasm_code._DECODED.clear()
    with (compact_calls() if arm == 'compact' else nullcontext()) as counts:
        start = perf_counter_ns()
        binary = wasm_budgets.build_direct(source, trap_reports=mode == 'trap_reports')
        elapsed = perf_counter_ns() - start
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    row = dict(sha256=sha256(binary).hexdigest(), wall_ns=elapsed, peak_rss_kib=peak)
    if counts is not None:
        row['records'] = records(counts)
    return row


def records(counts):
    total, used = counts.get('recorded', 0), counts.get('reused', 0)
    return dict(recorded=total, reused=used, unused=total - used, fallback=counts.get('fallback', 0))


def sample(name, mode, arm, count=None):
    with tempfile.TemporaryDirectory() as folder:
        receipt = Path(folder) / 'receipt.json'
        argv = [sys.executable, '-m', 'tools.profiling.wasm_pruning_pairs', '--worker', name, mode, arm,
                '--output', str(receipt)]
        if count is None:
            subprocess.run(argv, cwd=programs.ROOT, check=True, timeout=120)
            return json.loads(receipt.read_text())
        # Count a separate Python invocation. Its time and memory are never
        # compared with those of the ordinary processes.
        instructions = count(argv, programs.ROOT)
        if instructions <= 0:
            raise ValueError('Instruction counter returned no instructions')
        row = json.loads(receipt.read_text())
        del row['wall_ns'], row['peak_rss_kib']
        return dict(row, instructions=instructions)


def measure(name, mode, reference, counter, count):
    expected = records(reference['compact_pruning']['counts'])

    def pair(index, instrument=None):
        order = ARMS if index % 2 == 0 else ARMS[::-1]
        rows = {}
        for arm in order:
            row = sample(name, mode, arm, instrument)
            if row['sha256'] != reference['sha256']:
                raise ValueError(f'{name}/{mode}/{arm}: module differs from ordinary output')
            if arm == 'compact' and row['records'] != expected:
                raise ValueError(f'{name}/{mode}: call record coverage changed')
            rows[arm] = row
        return dict(order=order, **rows)

    rounds = [pair(i) for i in range(PAIRS)]
    result = dict(sha256=reference['sha256'], records=expected, rounds=rounds)
    result['median_paired_ratio'] = {
        metric: median(r['compact'][metric] / r['control'][metric] for r in rounds)
        for metric in ('wall_ns', 'peak_rss_kib')
    }
    if count is None:
        result['instructions'] = dict(unavailable=counter)
    elif counter != 'perf_event_open' and name != 'log-summary':
        result['instructions'] = dict(unavailable='Cachegrind limited to log-summary')
    else:
        # Alternate order across modes even when only one slow pair fits.
        samples = [pair(i + MODES.index(mode), count)
                   for i in range(2 if counter == 'perf_event_open' else 1)]
        ratio = median(r['compact']['instructions'] / r['control']['instructions'] for r in samples)
        result['instructions'] = dict(counter=counter, rounds=samples, median_paired_ratio=ratio)
    return result


def compare(reference):
    if reference.get('format') != 'crank.wasm-compiler-work.v1':
        raise ValueError('Expected a Direct Wasm compiler work report')
    try:
        counter, count = bench_changed.choose_counter()
    except SystemExit as error:
        counter, count = str(error), None
    workloads = {}
    for name in PARENT_WORKLOADS:
        workloads[name] = {mode: measure(name, mode, reference['workloads'][name][mode], counter, count)
                           for mode in MODES}
    return dict(format='crank.wasm-pruning-pairs.v1', workloads=workloads)


def summary(report):
    lines = ['## Direct Wasm compiler pruning trial', '',
             'Median paired compact / control ratios. Peak RSS covers the process. '
             'Instruction samples run separately and include startup.', '',
             '| Program | Mode | Used | Unused | Wall | Peak RSS | Instructions | Counter |',
             '| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |']
    for name, modes in report['workloads'].items():
        for mode, result in modes.items():
            ratios, counts = result['median_paired_ratio'], result['records']
            evidence = result['instructions']
            work = '—' if 'unavailable' in evidence else f"{evidence['median_paired_ratio']:.4f}"
            label = evidence.get('counter') or evidence['unavailable']
            lines.append(f"| {name} | {mode} | {counts['reused']} | {counts['unused']} | "
                         f"{ratios['wall_ns']:.4f} | {ratios['peak_rss_kib']:.4f} | {work} | {label} |")
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--reference', type=Path)
    source.add_argument('--worker', nargs=3)
    args = parser.parse_args()
    if (os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('GITHUB_EVENT_NAME') != 'workflow_dispatch'
            or os.environ.get('PYTHONHASHSEED') != '0'):
        parser.error('run via manual Wasm application evidence with PYTHONHASHSEED=0')
    if args.worker:
        data = worker(*args.worker)
    else:
        data = compare(json.loads(args.reference.read_text()))
        print(summary(data))
    args.output.write_text(json.dumps(data, indent=2) + '\n')


if __name__ == '__main__':
    main()

"""Combine competitor benchmark reports into one Markdown summary."""
import argparse
import json
from pathlib import Path
import statistics

NATIVE = ('unified-release', 'c', 'rust', 'go', 'zig')
ARENA_NATIVE = ('unified-native', 'c', 'rust', 'go', 'zig')
WASM = ('direct-wasm', 'clang-wasm')


def ms(value):
    return '—' if value is None else (f'{value:.2f}' if value < 100 else f'{value:.0f}')


def table(header, rows):
    return ['| ' + ' | '.join(header) + ' |', '| --- | --- |' + ' ---: |' * (len(header) - 2),
            *('| ' + ' | '.join(row) + ' |' for row in rows), '']


def programs(report):
    lines = ['## Programs (benchmark_programs.py)', '',
             f'{report["samples"]} rounds. Native: process wall ms (startup included). '
             'Wasm: guest ms in a fresh Node instance (startup, compile and instantiate excluded). '
             'Medians; the two groups are not comparable.', '']
    rows, wasm_rows, build_rows = [], [], []
    for workload, entry in report['workloads'].items():
        for size, runners in entry['runtime'].items():
            get = lambda key, metric: runners.get(key, {}).get(metric, {}).get('median_ms')
            rows.append([workload, size, *(ms(get(k, 'process_ms')) for k in NATIVE)])
            direct, clang = get('direct-wasm', 'guest_ms'), get('clang-wasm', 'guest_ms')
            ratio = f'{direct / clang:.2f}x' if direct and clang else '—'
            wasm_rows.append([workload, size, ms(direct), ms(clang), ratio])
        build = entry['build']
        build_rows.append([workload, *(ms(build.get(k + '_full_command', {}).get('median_ms'))
                                       for k in ('unified-release', 'direct-wasm', 'clang-wasm', *NATIVE[1:]))])
    lines += table(['Workload', 'Size', *NATIVE], rows)
    lines += table(['Workload', 'Size', 'Direct Wasm guest', 'Clang Wasm guest', 'Direct/Clang'], wasm_rows)
    lines += ['Full build command ms (warm caches):', '']
    lines += table(['Workload', 'unified-release', 'direct-wasm', 'clang-wasm', *NATIVE[1:]], build_rows)
    return lines


def arena(raw):
    def median(values):
        return statistics.median(values) if values else None
    def metric(size, key, mode, name):
        return median([s['metrics'][name] for s in raw['samples']
                       if (s['input'], s['variant'], s['mode']) == (size, key, mode) and name in s['metrics']])
    sizes = list(raw['workloads'])
    lines = ['## Config arena (benchmark_config_arena.py)', '',
             f'{raw["rounds"]} rounds. Native: process wall ms. Wasm: guest ms, first call and fourth call '
             '(three checked warmups). Medians.', '']
    lines += table(['Input', 'Bytes', *ARENA_NATIVE],
                   [[size, str(raw['workloads'][size]['bytes']),
                     *(ms(metric(size, k, 'process', 'process_ms')) for k in ARENA_NATIVE)] for size in sizes])
    rows = []
    for size in sizes:
        cells = {(k, m): metric(size, k, m, 'guest_ms') for k in WASM for m in ('first', 'fourth')}
        ratio = lambda m: (f'{cells["direct-wasm", m] / cells["clang-wasm", m]:.2f}x'
                           if cells['direct-wasm', m] and cells['clang-wasm', m] else '—')
        rows.append([size, *(ms(cells[k, m]) for m in ('first', 'fourth') for k in WASM), ratio('first'), ratio('fourth')])
    lines += table(['Input', 'Direct first', 'Clang first', 'Direct fourth', 'Clang fourth',
                    'Direct/Clang first', 'Direct/Clang fourth'], rows)
    keys = list(raw['artifacts'])
    lines += ['Build invocation ms (warm caches; Unified native reuses objects) and peak RSS KiB (large input):', '']
    lines += table(['Variant', 'Build ms', 'Artifact bytes', 'Peak RSS KiB'],
                   [[k, ms(median([b['ms'] for b in raw['build_samples'] if b['variant'] == k])),
                     str(raw['artifacts'][k]['bytes']), str(raw.get('rss_kib', {}).get(k, '—'))] for k in keys])
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--programs', type=Path)
    parser.add_argument('--arena', type=Path)
    parser.add_argument('--zig', type=Path)
    parser.add_argument('--commit', default='')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    lines = ['# Competitor benchmarks (discardable CI run)', '',
             f'Commit {args.commit or "unknown"} on a shared GitHub-hosted runner: timings are noisy '
             'and only indicate direction. Raw reports are in the run artifact.', '']
    for path, render in ((args.programs, lambda p: programs(json.loads(p.read_text()))),
                         (args.arena, lambda p: arena(json.loads(p.read_text()))),
                         (args.zig, lambda p: p.read_text().splitlines())):
        if path is None:
            continue
        lines += render(path) if path.exists() else [f'_{path.name} missing: that step failed._', '']
        lines.append('')
    if args.programs and args.programs.exists():
        system = json.loads(args.programs.read_text()).get('measurement_system', {})
        lines += [f'Runner CPU: {system.get("cpu", "unknown")}; versions: '
                  + '; '.join(v.splitlines()[0] for v in system.get('versions', {}).values()), '']
    args.output.write_text('\n'.join(lines) + '\n')


if __name__ == '__main__':
    main()

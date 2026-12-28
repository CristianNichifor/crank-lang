"""Combine competitor benchmark reports into one Markdown summary."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics

NATIVE = ('unified-release', 'c', 'rust', 'go', 'zig')
ARENA_NATIVE = ('unified-native', 'c', 'rust', 'go', 'zig')
WASM = ('direct-wasm', 'clang-wasm')


# Keep the expected PR matrix independent of the generators and of the report.
PR_PROGRAMS = ('expressions', 'packets', 'nbody', 'binary-trees', 'word-count', 'json',
               'sort', 'group-by', 'log-summary', 'config-check', 'kv')
PR_NATIVE_ROUNDS = {'small': 41, 'medium': 41, 'large': 21}
PR_WASM_ROUNDS = 5
PORT_CASES = {
    'hash-mix': {*PR_NATIVE_ROUNDS, 'tiny', 'zero', 'empty-input', 'only-newline', 'sign', 'space',
                 'two-newlines', 'too-many-digits', 'too-large'},
    'split-once': {*PR_NATIVE_ROUNDS, 'empty', 'edges', 'trailing-newline'},
}
PORT_RUNNERS = ('unified-release', 'c', 'blood', 'goose')
COVERAGE = ('The native ports job covers Blood and Goose on hash-mix and split-once. '
            'Their results for the eleven programs and Wasm are unmeasured.')


def require_config_checks(report):
    """Match every timed port and the debug build to the config oracle before quoting times."""
    inputs = report.get('inputs', {}).get('config-check', {})
    checks = report['workloads']['config-check'].get('checks', {})
    required = {*PR_NATIVE_ROUNDS, 'good', 'wrong-types', 'columns', 'duplicates', 'bad-utf8-string',
                'depth-over', 'many-problems', 'at-limit', 'too-large', *(f'random-{i}' for i in range(24))}
    missing = required.difference(inputs)
    if missing:
        raise ValueError(f'Missing config-check oracle inputs: {sorted(missing)}')
    for name, case in inputs.items():
        if not {'bytes', 'expected_status', 'expected_stdout', 'expected_stderr'}.issubset(case):
            raise ValueError(f'config-check/{name}: missing oracle metadata')
        expected = (case['expected_status'], case['expected_stdout'], case['expected_stderr'])
        for key in (*NATIVE, 'unified-debug', *WASM):
            found = checks.get(name, {}).get(key, {})
            if (found.get('status'), found.get('stdout'), found.get('stderr')) != expected:
                raise ValueError(f'config-check/{name}/{key}: missing or mismatched diagnostics')
            if key in WASM and found.get('consumed_bytes') != case['bytes']:
                raise ValueError(f'config-check/{name}/{key}: incomplete input consumption')


def valid_sha256(value):
    return isinstance(value, str) and len(value) == 64 and set(value) <= set('0123456789abcdef')


def valid_kv_stdout(record):
    return (isinstance(record, dict) and set(record) == {'bytes', 'sha256'} and
            type(record['bytes']) is int and record['bytes'] >= 0 and valid_sha256(record['sha256']) and
            (record['bytes'] == 0) == (record['sha256'] == hashlib.sha256(b'').hexdigest()))


def require_kv_checks(report):
    """Require the same initial store, response and final directory for each port."""
    inputs = report.get('inputs', {}).get('kv', {})
    checks = report['workloads']['kv'].get('checks', {})
    required = {*PR_NATIVE_ROUNDS, 'list', 'empty', 'no-final-newline', 'missing', 'longest-value',
                'bad-line', 'bad-key', 'no-store', 'usage'}
    missing = required.difference(inputs)
    if missing:
        raise ValueError(f'Missing kv oracle inputs: {sorted(missing)}')
    for name, case in inputs.items():
        verb = 'drop' if name == 'usage' else 'list' if name in ('no-store', 'list') else 'batch'
        names = set() if name in ('no-store', 'usage') else {'s.kv'}
        if (case.get('args') != ['s.kv', verb] or type(case.get('bytes')) is not int or case['bytes'] < 0 or
                type(case.get('expected_status')) is not int or case['expected_status'] not in (0, 1, 2) or
                not valid_kv_stdout(case.get('expected_stdout')) or 'expected_final_files' not in case):
            raise ValueError(f'kv/{name}: missing oracle metadata')
        for files in (case.get('files', {}), case['expected_final_files']):
            if (not isinstance(files, dict) or set(files) != names or
                    not all(valid_sha256(value) for value in files.values())):
                raise ValueError(f'kv/{name}: invalid store fingerprints')
        expected = (case['expected_status'], case['expected_stdout'], case['expected_final_files'])
        for key in (*NATIVE, 'unified-debug', *WASM):
            found = checks.get(name, {}).get(key, {})
            if (type(found.get('status')) is not int or not valid_kv_stdout(found.get('stdout')) or
                    (found['status'], found['stdout'], found.get('final_files')) != expected):
                raise ValueError(f'kv/{name}/{key}: missing or mismatched response or final files')
            if key in WASM:
                count = found.get('consumed_bytes')
                if (type(count) is not int or not 0 <= count <= case['bytes'] or
                        (expected[0] != 2 and count != case['bytes'])):
                    raise ValueError(f'kv/{name}/{key}: invalid input consumption')


def require_complete(report, *, native_ports=False):
    """Reject missing cells, incorrect clocks, truncated rounds and invalid timings on PRs."""
    missing = []
    workloads = PORT_CASES if native_ports else PR_PROGRAMS
    runners = PORT_RUNNERS if native_ports else (*NATIVE, *WASM)
    for name in workloads:
        entry = report.get('workloads', {}).get(name, {})
        for size, rounds in PR_NATIVE_ROUNDS.items():
            cells = entry.get('runtime', {}).get(size, {})
            for key in runners:
                metric = 'guest_ms' if key in WASM else 'process_ms'
                count = PR_WASM_ROUNDS if key in WASM else rounds
                cell = cells.get(key, {})
                timing = cell if native_ports else cell.get(metric, {})
                values = timing.get('samples_ms', [])
                if (not isinstance(values, list) or len(values) != count or
                        not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in values) or
                        timing.get('median_ms') != statistics.median(values)):
                    missing.append(f'{name}/{size}/{key}/{metric}')
    if missing:
        raise ValueError(f'{len(missing)} missing or invalid measurements: ' + ', '.join(missing))
    if native_ports:
        for name, required in PORT_CASES.items():
            entry = report['workloads'][name]
            inputs = entry.get('inputs', {})
            absent = required.difference(inputs)
            if absent:
                raise ValueError(f'Missing {name} oracle inputs: {sorted(absent)}')
            for case, oracle in inputs.items():
                for runner in PORT_RUNNERS:
                    found = entry.get('checks', {}).get(case, {}).get(runner, {})
                    if ('expected_status' not in oracle or 'expected_stdout' not in oracle or
                            found.get('status') != oracle['expected_status'] or
                            found.get('stdout') != oracle['expected_stdout']):
                        raise ValueError(f'{name}/{case}/{runner}: missing or mismatched output')
        return
    if (report.get('native_rounds') != PR_NATIVE_ROUNDS or report.get('samples') != PR_WASM_ROUNDS
            or report.get('complete') is not True):
        raise ValueError('Program validation incomplete or declared rounds do not match the PR matrix')
    require_config_checks(report)
    require_kv_checks(report)


def ms(value):
    return '—' if value is None else (f'{value:.2f}' if value < 100 else f'{value:.0f}')


def table(header, rows):
    return ['| ' + ' | '.join(header) + ' |', '| --- | --- |' + ' ---: |' * (len(header) - 2),
            *('| ' + ' | '.join(row) + ' |' for row in rows), '']


def paired(samples, reference):
    """Median of the per-round ratios and the middle half of them."""
    if not samples or not reference:
        return '—'
    ratios = [a / b for a, b in zip(samples, reference, strict=True)]
    low, middle, high = statistics.quantiles(ratios, n=4, method='inclusive') if len(ratios) > 1 else ratios * 3
    return f'{middle:.2f}x [{low:.2f}–{high:.2f}]'


def programs(report):
    rounds = ', '.join(f'{count} {size}' for size, count in report['native_rounds'].items())
    lines = ['## Programs (benchmark_programs.py)', '',
             f'Native: process wall ms (startup included), rounds: {rounds}. '
             f'Wasm: guest ms in a fresh Node instance (startup, compile and instantiate excluded), {report["samples"]} rounds. '
             'Each group uses its own clock. Each ratio is the median of the paired rounds. '
             'Brackets show the middle half of individual ratios.', '']
    if 'config-check' in report['workloads']:
        count = len(report['workloads']['config-check'].get('checks', {}))
        lines += [f'Config check recorded {count} stdin cases. The timings cover whitespace scanning '
                  'and validation of a small schema. They exclude the file and JSON Lines modes.', '']
    intervals = []
    rows, ratio_rows, wasm_rows, build_rows = [], [], [], []
    for workload, entry in report['workloads'].items():
        for size, runners in entry['runtime'].items():
            get = lambda key, metric: runners.get(key, {}).get(metric, {}).get('median_ms')
            samples = lambda key, metric: runners.get(key, {}).get(metric, {}).get('samples_ms')
            rows.append([workload, size, *(ms(get(k, 'process_ms')) for k in NATIVE)])
            ratio_rows.append([workload, size, *(paired(samples(k, 'process_ms'), samples('c', 'process_ms'))
                                                 for k in NATIVE if k != 'c')])
            wasm_rows.append([workload, size, *(ms(get(k, 'guest_ms')) for k in WASM),
                              paired(*(samples(k, 'guest_ms') for k in WASM))])
            if 'paired' in entry:
                def interval(key):
                    record = entry['paired'][size].get(key)
                    if record is None:
                        return '—'
                    low, high = record['interval95']
                    return f'{low:.3f}–{high:.3f}'
                intervals.append([workload, size, *(interval(k) for k in NATIVE if k != 'c'), interval('direct-wasm')])
        build = entry['build']
        build_rows.append([workload, *(ms(build.get(k + '_full_command', {}).get('median_ms'))
                                       for k in ('unified-release', 'direct-wasm', 'clang-wasm', *NATIVE[1:]))])
    lines += table(['Workload', 'Size', *NATIVE], rows)
    lines += table(['Workload', 'Size', *(f'{k} / c' for k in NATIVE if k != 'c')], ratio_rows)
    lines += table(['Workload', 'Size', 'Direct Wasm guest', 'Clang Wasm guest', 'Direct/Clang'], wasm_rows)
    if intervals:
        lines += ['## Approximate 95% bootstrap intervals for the median paired ratios', '',
                  'These intervals describe the sampled rounds on this runner. '
                  'Few Wasm rounds limit precision. Repeat on a quiet host before claiming a win.', '']
        lines += table(['Workload', 'Size', *(f'{k} / c' for k in NATIVE if k != 'c'), 'Direct/Clang'], intervals)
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
    parser.add_argument('--require-complete', action='store_true', help='Require the full PR measurement matrix')
    parser.add_argument('--arena', type=Path)
    parser.add_argument('--zig', type=Path)
    parser.add_argument('--commit', default='')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    lines = ['# Competitor benchmarks (discardable CI run)', '',
             f'Commit {args.commit or "unknown"} on a shared GitHub-hosted runner: timings are noisy '
             'and only indicate direction. Raw reports are in the run artifact.', '']
    lines += [COVERAGE, '']
    report = json.loads(args.programs.read_text()) if args.programs and args.programs.exists() else None
    if args.require_complete:
        try:
            if report is None:
                raise ValueError('Missing programs report')
            require_complete(report)
        except ValueError as error:
            lines += ['## Incomplete competitor measurements', '', str(error), '']
            args.output.write_text('\n'.join(lines) + '\n')
            raise SystemExit(str(error))
    if report is not None:
        system = report.get('measurement_system', {})
        lines[2:2] = [f'Processor: **{system.get("cpu", "unknown")}**. Compare ratios only between runs on the same one.', '']
        lines += programs(report)
    elif args.programs:
        lines += [f'_{args.programs.name} missing: that step failed._', '']
    for path, render in ((args.arena, lambda p: arena(json.loads(p.read_text()))),
                         (args.zig, lambda p: p.read_text().splitlines())):
        if path is None:
            continue
        lines += render(path) if path.exists() else [f'_{path.name} missing: that step failed._', '']
        lines.append('')
    if report is not None:
        lines += ['Versions: '
                  + '; '.join(v.splitlines()[0] for v in system.get('versions', {}).values()), '']
    args.output.write_text('\n'.join(lines) + '\n')


if __name__ == '__main__':
    main()

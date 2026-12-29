"""Combine competitor benchmark reports into one Markdown summary."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

NATIVE = ('unified-release', 'c', 'rust', 'go', 'zig', 'blood', 'goose')
ARENA_NATIVE = ('unified-native', 'c', 'rust', 'go', 'zig')
WASM = ('direct-wasm', 'clang-wasm')


# Keep the expected PR matrix independent of the generators and of the report.
PR_PROGRAMS = ('expressions', 'packets', 'nbody', 'binary-trees', 'word-count', 'json',
               'sort', 'group-by', 'log-summary', 'config-check', 'kv', 'hash-mix', 'split-once')
PROGRAM_GROUPS = {
    'kv': ('kv',),
    'config': ('json', 'config-check', 'nbody'),
    'trees': ('packets', 'binary-trees', 'sort'),
    'logs': ('word-count', 'expressions', 'log-summary'),
    'ports': ('hash-mix', 'split-once', 'group-by'),
}
PR_NATIVE_ROUNDS = {'small': 41, 'medium': 41, 'large': 21}
PR_WASM_ROUNDS = 5
PORT_CASES = {
    'hash-mix': {*PR_NATIVE_ROUNDS, 'tiny', 'zero', 'empty-input', 'only-newline', 'sign', 'space',
                 'two-newlines', 'too-many-digits', 'too-large'},
    'split-once': {*PR_NATIVE_ROUNDS, 'empty', 'edges', 'trailing-newline'},
}
COVERAGE = ('The full comparison runs Crank, C, Rust, Go, Zig, Blood and Goose natively on 13 workloads. '
            'The two Wasm engines run Crank only.')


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


def valid_timing(timing, count):
    values = timing.get('samples_ms', [])
    return (isinstance(values, list) and len(values) == count
            and all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in values)
            and timing.get('median_ms') == statistics.median(values))


def require_complete(report, *, expected_programs=PR_PROGRAMS):
    """Reject missing cells, incorrect clocks, truncated rounds and invalid timings on PRs."""
    missing = []
    runners = (*NATIVE, *WASM)
    for name in expected_programs:
        entry = report.get('workloads', {}).get(name, {})
        for size, rounds in PR_NATIVE_ROUNDS.items():
            cells = entry.get('runtime', {}).get(size, {})
            for key in runners:
                metric = 'guest_ms' if key in WASM else 'process_ms'
                count = PR_WASM_ROUNDS if key in WASM else rounds
                cell = cells.get(key, {})
                timing = cell.get(metric, {})
                if not valid_timing(timing, count):
                    missing.append(f'{name}/{size}/{key}/{metric}')
    if missing:
        raise ValueError(f'{len(missing)} missing or invalid measurements: ' + ', '.join(missing))
    exact_keys('workloads', report['workloads'], expected_programs)
    for name, entry in report['workloads'].items():
        exact_keys(f'{name}/runtime', entry['runtime'], PR_NATIVE_ROUNDS)
        for size, timings in entry['runtime'].items():
            exact_keys(f'{name}/{size}', timings, runners)
        if name in PORT_CASES:
            inputs = report.get('inputs', {}).get(name, {})
            exact_keys(f'{name} oracle inputs', inputs, PORT_CASES[name])
            check_outputs(name, entry, inputs)
    if (report.get('native_rounds') != PR_NATIVE_ROUNDS or report.get('samples') != PR_WASM_ROUNDS
            or report.get('complete') is not True):
        raise ValueError('Program validation incomplete or declared rounds do not match the PR matrix')
    if 'config-check' in expected_programs:
        require_config_checks(report)
    if 'kv' in expected_programs:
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
    rounds = ', '.join(f'{count} rounds for {size}' for size, count in report['native_rounds'].items())
    lines = ['## Program timings', '',
             f'Native process times include startup. Each workload runs {rounds}. '
             f'Crank Wasm runs {report["samples"]} rounds in fresh Node instances. '
             'Wasm ratios use guest time only. Each ratio is the median of paired rounds. '
             'Brackets show the middle half of individual ratios.', '']
    if 'config-check' in report['workloads']:
        count = len(report['workloads']['config-check'].get('checks', {}))
        lines += [f'Config check recorded {count} stdin cases. The timings cover whitespace scanning '
                  'and validation of a small schema. They exclude the file and JSON Lines modes.', '']
    engines = (*NATIVE, *WASM)
    wasm_metrics = ('process_ms', 'node_start_to_entry_ms', 'adapter_load_and_read_ms',
                    'compile_ms', 'instantiate_ms', 'guest_ms')
    stages = ('frontend_through_typed_ir', 'direct_binary_and_manifest_in_memory', 'direct_artifacts_from_typed_ir')
    rows, ratio_rows, wasm_rows, intervals = [], [], [], []
    build_rows, size_rows, stage_rows, wasm_times = [], [], [], []
    for workload, entry in report['workloads'].items():
        for size, runners in entry['runtime'].items():
            get = lambda key, metric: runners.get(key, {}).get(metric, {}).get('median_ms')
            samples = lambda key, metric: runners.get(key, {}).get(metric, {}).get('samples_ms')
            rows.append([workload, size, *(ms(get(k, 'process_ms')) for k in NATIVE)])
            ratio_rows.append([workload, size, *(paired(samples(k, 'process_ms'), samples('c', 'process_ms'))
                                                 for k in NATIVE if k != 'c')])
            wasm_rows.append([workload, size, *(ms(get(k, 'guest_ms')) for k in WASM),
                              paired(*(samples(k, 'guest_ms') for k in WASM))])
            for engine in WASM:
                if engine in runners:
                    wasm_times.append([workload, size, engine, *(ms(get(engine, metric)) for metric in wasm_metrics)])
            if 'paired' in entry:
                def interval(key):
                    record = entry['paired'][size].get(key)
                    if record is None:
                        return '—'
                    low, high = record['interval95']
                    return f'{low:.3f}–{high:.3f}'
                intervals.append([workload, size, *(interval(k) for k in NATIVE if k != 'c'), interval('direct-wasm')])
        build = entry['build']
        build_rows.append([workload, *(ms(build.get(k + '_full_command', {}).get('median_ms')) for k in engines)])
        artifacts = entry.get('artifacts', {})
        size_rows.append([workload, *(str(artifacts.get(k, {}).get('bytes', '—')) for k in engines)])
        if any(stage in build for stage in stages):
            stage_rows.append([workload, *(ms(build.get(stage, {}).get('median_ms')) for stage in stages)])
    lines += ['### Native process time (median ms)', '']
    lines += table(['Workload', 'Size', *NATIVE], rows)
    lines += table(['Workload', 'Size', *(f'{k} / c' for k in NATIVE if k != 'c')], ratio_rows)
    lines += ['### Crank Wasm guest time (median ms)', '']
    lines += table(['Workload', 'Size', 'Direct Wasm guest', 'Clang Wasm guest', 'Direct/Clang'], wasm_rows)
    if intervals:
        lines += ['### Approximate 95% bootstrap intervals for the median paired ratios', '',
                  'These intervals describe the sampled rounds on this runner. '
                  'Few Wasm rounds limit precision. Repeat on a quiet host before claiming a win.', '']
        lines += table(['Workload', 'Size', *(f'{k} / c' for k in NATIVE if k != 'c'), 'Direct/Clang'], intervals)
    lines += ['### Full build command time (median ms, warm caches)', '',
              'These measurements include compiler startup and may reuse cached artifacts.', '']
    lines += table(['Workload', *engines], build_rows)
    lines += ['### Artifact bytes', '', 'Executable and Wasm module sizes include any debug data.', '']
    lines += table(['Workload', *engines], size_rows)
    if stage_rows:
        lines += ['### Crank build stages (median ms)', '']
        lines += table(['Workload', 'Frontend through typed IR', 'Direct binary and manifest in memory',
                        'Direct artifacts from typed IR'], stage_rows)
    if wasm_times:
        lines += ['### Crank Wasm process and guest measurements (median ms)', '']
        lines += table(['Workload', 'Size', 'Engine', 'Process', 'Node startup', 'Adapter and input',
                        'Compile', 'Instantiate', 'Guest'], wasm_times)
    return lines


def arena(raw):
    def median(values):
        return statistics.median(values) if values else None
    def metric(size, key, mode, name):
        return median([s['metrics'][name] for s in raw['samples']
                       if (s['input'], s['variant'], s['mode']) == (size, key, mode) and name in s['metrics']])
    sizes = list(raw['workloads'])
    lines = ['## Standalone config arena', '',
             'This separate benchmark covers five native implementations and both Crank Wasm engines.', '',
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


def read_report(path):
    def unique(pairs):
        data = {}
        for key, value in pairs:
            if key in data:
                raise ValueError(f'{path}: duplicate key {key}')
            data[key] = value
        return data
    return json.loads(path.read_text(), object_pairs_hook=unique)


def exact_keys(label, mapping, keys):
    if not isinstance(mapping, dict) or set(mapping) != set(keys):
        raise ValueError(f'{label}: expected exactly {sorted(keys)}')


def oracle_inputs(name):
    # Recreate one dataset at a time, independently of the downloaded reports.
    from tools.bench.benchmark_programs import GENERATORS, interpreted
    inputs, interpreter = {}, {}
    for case in GENERATORS[name]():
        oracle = inputs[case.name] = case.metadata()
        if name in PR_PROGRAMS and interpreted(name, case):
            interpreter[case.name] = {'status': case.status, 'stdout': oracle['expected_stdout']}
            if case.final_files is not None:
                interpreter[case.name]['final_files'] = oracle['expected_final_files']
    return inputs, interpreter


def check_evidence(name, entry, inputs):
    expected, interpreter = oracle_inputs(name)
    if entry['interpreter'] != interpreter:
        raise ValueError(f'{name}: missing or mismatched interpreter checks')
    if inputs != expected:
        raise ValueError(f'{name}: missing or stale oracle inputs')
    runners = (*NATIVE, *WASM, 'unified-debug')
    for field in ('commands', 'artifacts'):
        exact_keys(f'{name}/{field}', entry[field], runners)
    for key, artifact in entry['artifacts'].items():
        if (not entry['commands'][key] or type(artifact['bytes']) is not int or artifact['bytes'] <= 0
                or not valid_sha256(artifact['sha256'])):
            raise ValueError(f'{name}/{key}: invalid command or artifact')
    if name not in PORT_CASES:
        check_outputs(name, entry, inputs)


def check_outputs(name, entry, inputs):
    runners = (*NATIVE, *WASM, 'unified-debug')
    exact_keys(f'{name}/checks', entry.get('checks'), inputs)
    for case, oracle in inputs.items():
        if type(oracle.get('expected_status')) is not int or 'expected_stdout' not in oracle:
            raise ValueError(f'{name}/{case}: missing oracle metadata')
        results = entry['checks'][case]
        exact_keys(f'{name}/{case}', results, runners)
        for key, result in results.items():
            if (type(result.get('status')) is not int or result['status'] != oracle['expected_status']
                    or result.get('stdout') != oracle['expected_stdout']):
                raise ValueError(f'{name}/{case}/{key}: mismatched outcome')


def check_rounds(name, entry):
    exact_keys(f'{name}/build_commands', entry['build_commands'], (*NATIVE, *WASM))
    for key in (*NATIVE, *WASM):
        if not entry['build_commands'][key]:
            raise ValueError(f'{name}/{key}: missing timed build command')
        sample = entry['build'][key + '_full_command']
        if not valid_timing(sample, PR_WASM_ROUNDS):
            raise ValueError(f'{name}/{key}: incomplete build timings')
    for size, count in PR_NATIVE_ROUNDS.items():
        cells = entry['runtime'][size]
        for kind, keys, rounds, metric, reference in (
            ('native', NATIVE, count, 'process_ms', 'c'),
            ('wasm', WASM, PR_WASM_ROUNDS, 'guest_ms', 'clang-wasm'),
        ):
            orders = entry['orders'][size][kind]
            if len(orders) != rounds or any(sorted(order) != sorted(keys) for order in orders):
                raise ValueError(f'{name}/{size}/{kind}: incomplete round orders')
            base = cells[reference][metric]['samples_ms']
            for key in keys:
                if key == reference:
                    continue
                pair = entry['paired'][size][key]
                samples = cells[key][metric]['samples_ms']
                ratios = [a / b for a, b in zip(samples, base, strict=True)]
                low, high = pair['interval95']
                if (pair['reference'] != reference or pair['metric'] != metric or pair['ratios'] != ratios
                        or pair['median_ratio'] != statistics.median(ratios)
                        or not 0 < low <= high or not math.isfinite(high)):
                    raise ValueError(f'{name}/{size}/{key}: invalid paired ratios')


def check_validation(report, validation, commit):
    for field in ('complete', 'inputs', 'seed', 'source_sha256', 'system'):
        if report[field] != validation[field]:
            raise ValueError(f'{field} changed since validation')
    if report['seed'] != 173205 or not report['source_sha256'] or not all(
            valid_sha256(digest) for digest in report['source_sha256'].values()):
        raise ValueError('Missing source hashes or stale seed')
    system = report['measurement_system']
    for field in ('cpu', 'versions', 'git_head', 'compiler_sha256'):
        if not system[field] or system[field] != report['system'][field]:
            raise ValueError(f'{field} missing or changed since validation')
    for key in ('blood', 'goose'):
        if not system['versions'].get(key) or not valid_sha256(system['compiler_sha256'].get(key)):
            raise ValueError(f'{key}: missing compiler identity')
    if system['git_head'] != commit:
        raise ValueError('Stale program commit')
    exact_keys('validated workloads', validation['workloads'], report['workloads'])
    for name, entry in report['workloads'].items():
        original = validation['workloads'][name]
        for field in ('checks', 'commands', 'artifacts', 'interpreter'):
            if original[field] != entry[field]:
                raise ValueError(f'{name}/{field} changed since validation')
        if name == 'log-summary':
            cli = entry['native_cli']
            if cli != original['native_cli']:
                raise ValueError('log-summary CLI checks changed since validation')
            for case, status in (('named-file', 0), ('missing-file', 1), ('usage', 1)):
                results = cli[case]['results']
                exact_keys(f'log-summary/{case}', results, (*NATIVE, 'unified-debug'))
                if any(result['status'] != status for result in results.values()):
                    raise ValueError(f'log-summary/{case}: incorrect CLI status')
        check_evidence(name, entry, report['inputs'][name])
        check_rounds(name, entry)


def program_groups(root, commit):
    """Check the disjoint union without pooling samples or system metadata across hosts."""
    groups = tuple(PROGRAM_GROUPS)
    if not commit or {p.name for p in root.iterdir() if p.is_dir()} != set(groups):
        raise ValueError(f'Expected a commit and exactly these groups: {groups}')
    assigned = [name for names in PROGRAM_GROUPS.values() for name in names]
    if sorted(assigned) != sorted(PR_PROGRAMS):
        raise ValueError('Duplicate or missing program assignment')
    lines = ['Verified 351 program timings across 13 workloads, 3 sizes and 9 implementations. '
             'Compare ratios only within a host. Each host directory includes its raw reports and host.txt.', '']
    compiler_hashes = None
    for group in groups:
        directory = root / group
        host = (directory / 'host.txt').read_text().splitlines()
        if len(host) < 2 or host[0] != commit:
            raise ValueError(f'{group}: missing or stale host information')
        report = read_report(directory / 'programs/report.json')
        workloads = PROGRAM_GROUPS[group]
        exact_keys(group, report['workloads'], workloads)
        exact_keys(f'{group}/inputs', report['inputs'], workloads)
        require_complete(report, expected_programs=workloads)
        check_validation(report, read_report(directory / 'programs/validation.json'), commit)
        system = report['measurement_system']
        if compiler_hashes is not None and compiler_hashes != system['compiler_sha256']:
            raise ValueError(f'{group}: compiler fingerprints differ across groups')
        compiler_hashes = system['compiler_sha256']
        lines += [f'# Host {group} — {system["cpu"]}', '',
                  'Versions: ' + '; '.join(v.splitlines()[0] for v in system['versions'].values()), '']
        lines += programs(report)
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--programs', type=Path)
    source.add_argument('--program-groups', type=Path, help='Validate all five program groups')
    parser.add_argument('--require-complete', action='store_true', help='Require the full PR measurement matrix')
    parser.add_argument('--arena', type=Path)
    parser.add_argument('--zig', type=Path)
    parser.add_argument('--commit', default='')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    lines = ['# Competitor benchmarks (discardable CI run)', '',
             f'Commit {args.commit or "unknown"} on shared GitHub-hosted runners: timings are noisy '
             'and only indicate direction. Raw reports are in the run artifact.', '']
    lines += [COVERAGE, '']
    try:
        report = read_report(args.programs) if args.programs and args.programs.exists() else None
        if args.program_groups:
            lines += program_groups(args.program_groups, args.commit)
        elif args.require_complete:
            if report is None:
                raise ValueError('Missing programs report')
            require_complete(report)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, ArithmeticError) as error:
        lines += ['## Incomplete competitor measurements', '', str(error), '']
        args.output.write_text('\n'.join(lines) + '\n')
        raise SystemExit(str(error))
    if report is not None:
        system = report.get('measurement_system', {})
        lines[2:2] = [f'Processor: **{system.get("cpu", "unknown")}**. Compare ratios only between runs on the same one.', '']
        lines += programs(report)
    elif args.programs:
        lines += [f'_{args.programs.name} missing: that step failed._', '']
    if args.program_groups and (args.arena or args.zig):
        lines += ['# Additional measurements on the config host', '']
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

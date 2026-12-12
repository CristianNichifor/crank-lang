"""Verify and measure paired native byte-slice equality builds from committed revisions."""

import argparse
import base64
from datetime import datetime, timezone
import json
import platform
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tarfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_config as bench
from tools.bench.benchmark_scalar_locals import standard_sections_hash
from tools.profiling.profile_config import PHASES, describe


ROOT = Path(__file__).resolve().parents[2]
BASELINE = 'b9e3fad993db4d3884fa9ae99bd6f265b5af8014'
HISTORICAL = Path('benchmarks/config/profile/results/6751c34/raw.json')
SEED = 2096128
MODES = ('baseline', 'phases')
REVISIONS = ('baseline', 'candidate')
BACKENDS = (*REVISIONS, 'c')
CORPUS_FILES = (
    'tools/bench/benchmark_config.py', 'benchmarks/config/main.c', 'tests/test_config_program.py',
    'examples/config/sample.cfg', 'examples/config/malformed.cfg', 'examples/config-report.crk',
    'tools/bench/benchmark_programs_wasm.mjs', 'runtime/js/wasm-runtime.mjs', 'tools/profiling/profile_config_native.py',
    'tools/profiling/profile_config_reference.py',
)
HARNESS_FILES = (
    *CORPUS_FILES, 'tools/bench/benchmark_native_byte_equality.py', 'tools/bench/benchmark_scalar_locals.py',
    'tools/bench/benchmark_programs.py', 'tools/profiling/profile_config.py',
)
NATIVE_BUILD = '''\
import json
from pathlib import Path
import sys

module = __import__(sys.argv[1])
print(json.dumps(module.prepare(Path(sys.argv[2]), {"clang": sys.argv[3]})))
'''


def utc():
    return datetime.now(timezone.utc).isoformat()


def run(args, cwd=ROOT, wire=None, check=True):
    result = subprocess.run(args, cwd=cwd, input=wire, capture_output=True, timeout=120)
    if check and (result.returncode or result.stderr):
        raise RuntimeError(f'{args!r}: exit {result.returncode}, stderr {result.stderr[:2000]!r}')
    return result


def revision(value):
    if not re.fullmatch(r'[0-9a-f]{7,40}', value):
        raise ValueError('Specify the candidate by commit hash')
    return run(['git', 'rev-parse', '--verify', f'{value}^{{commit}}']).stdout.decode().strip()


def file_pin(path):
    data = path.read_bytes()
    return {'bytes': len(data), 'sha256': bench.sha(data)}


def inventory(root):
    return {str(path.relative_to(root)): file_pin(path)
            for path in sorted(root.rglob('*')) if path.is_file()}


def harness_pins():
    return {name: file_pin(ROOT/name) for name in HARNESS_FILES}


def tools_info():
    paths = {tool: shutil.which(tool) for tool in ('git', 'clang', 'node')}
    missing = [tool for tool, path in paths.items() if not path]
    if missing:
        raise RuntimeError(f'Missing tools: {missing}')
    paths['python'] = sys.executable
    return {name: {'path': str(Path(path).absolute()), 'resolved': str(Path(path).resolve()),
                   **file_pin(Path(path)),
                   'version': run([path, '--version']).stdout.decode().strip()}
            for name, path in paths.items()}


def snapshot(dest, label, commit):
    source = dest/'source'/label
    source.mkdir(parents=True)
    args = ['git', 'archive', '--format=tar', commit]
    archive = dest/f'{label}.tar'
    archive.write_bytes(run(args).stdout)
    with tarfile.open(archive, 'r') as tar:
        tar.extractall(source, filter='data')
    return source, {'commit': commit, 'command': args, **file_pin(archive)}


def build_native(source, dest, tools, module):
    args = [tools['python']['path'], '-B', '-c', NATIVE_BUILD, module, str(dest), tools['clang']['path']]
    ready = json.loads(run(args, cwd=source).stdout)
    return {'command': args, 'cwd': str(source), **ready}


def build_wasm(source, dest, tools, backend, wire, expected):
    flags = ['--wasm-backend', 'direct'] if backend == 'direct-wasm' else ['--release']
    args = [tools['python']['path'], '-B', str(source/'crank'), 'build',
            str(source/'examples/config-report.crk'), '--target', 'wasm', *flags, '-o', str(dest)]
    run(args, cwd=source)
    wasm = dest/'module.wasm'
    check = [tools['node']['path'], *bench.NODE_FLAGS, str(source/'tools/bench/benchmark_programs_wasm.mjs'), str(wasm)]
    result = json.loads(run(check, cwd=source, wire=wire).stdout)
    actual = (result['status'], base64.b64decode(result['stdout_base64'], validate=True))
    if actual != expected or result['consumed_bytes'] != len(wire):
        raise AssertionError(f'Wasm control differs from oracle: {wasm}')
    return {'build': args, 'verify': check, 'cwd': str(source), **file_pin(wasm),
            'standard_sections_sha256': standard_sections_hash(wasm),
            'status': actual[0], 'stdout': actual[1].decode(), 'consumed_bytes': result['consumed_bytes']}


def unique_keys(items):
    obj = {}
    for key, value in items:
        if key in obj:
            raise ValueError(f'Duplicate JSON key: {key!r}')
        obj[key] = value
    return obj


def native_call(path, wire, expected, backend, mode, *, measure=False):
    if measure and mode == 'baseline':
        start = time.perf_counter_ns()
        result = run([path], wire=wire, check=False)
        process_ns = time.perf_counter_ns() - start
    else:
        result = run([path], wire=wire, check=False)
        process_ns = None
    actual = (result.returncode, result.stdout)
    if actual != expected:
        raise AssertionError(f'{path}: expected {expected!r}, got {actual!r}, stderr {result.stderr[:1000]!r}')
    if mode == 'baseline':
        if result.stderr:
            raise ValueError(f'{path}: unexpected stderr {result.stderr[:1000]!r}')
        return {'process_ns': process_ns}
    if result.stderr.count(b'\n') != 1 or not result.stderr.endswith(b'\n'):
        raise ValueError(f'{path}: expected one profiling JSON line')
    record = json.loads(result.stderr, object_pairs_hook=unique_keys)
    if (set(record) != {'backend', 'mode', 'counters', 'phase_ns'} or
            record['backend'] != backend or record['mode'] != 'phases' or record['counters'] != {}):
        raise ValueError(f'{path}: unexpected phase record {record!r}')
    phases = record['phase_ns']
    if not isinstance(phases, dict) or set(phases) != set(PHASES):
        raise ValueError(f'{path}: unexpected phase names {phases!r}')
    if any(type(ns) is not int or ns < 0 for ns in phases.values()):
        raise ValueError(f'{path}: invalid phase values {phases!r}')
    return {'phase_ns': phases}


def input_record(wire, expected):
    return {'bytes': len(wire), 'sha256': bench.sha(wire), 'expected_status': expected[0],
            'expected_stdout': expected[1].decode()}


def content_pin(record):
    return {key: record[key] for key in ('bytes', 'sha256')}


def pins(dest):
    return {'sources': inventory(dest/'source'), 'builds': inventory(dest/'build'),
            'archives': {label: file_pin(dest/f'{label}.tar') for label in REVISIONS},
            'workload': file_pin(dest/'large.cfg'), 'harness': harness_pins()}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2)+'\n')


def verify(dest, candidate):
    if dest.exists() and any(dest.iterdir()):
        raise ValueError(f'Verification output must be empty: {dest}')
    tools = tools_info()
    commits = {'baseline': BASELINE, 'candidate': candidate}
    harness = harness_pins()
    sources, archives = {}, {}
    for label, commit in commits.items():
        sources[label], archives[label] = snapshot(dest, label, commit)
    before_sources = inventory(dest/'source')
    for name in CORPUS_FILES:
        if any(before_sources.get(f'{label}/{name}') != harness[name] for label in REVISIONS):
            raise ValueError(f'Configuration workload, tool or oracle changed: {name}')
    wire, expected = bench.workloads()['large']
    (dest/'large.cfg').write_bytes(wire)
    input_info = input_record(wire, expected)
    history = json.loads((sources['baseline']/HISTORICAL).read_bytes())
    if input_info != history['input']:
        raise ValueError('Large input differs from archived native configuration profile')
    native = {}
    wasm = {}
    for label, source in sources.items():
        native[label] = build_native(source, dest/'build'/label/'native', tools, 'profile_config_native')
        wasm[label] = {
            backend: build_wasm(source, dest/'build'/label/backend, tools, backend, wire, expected)
            for backend in bench.WASM
        }
        print(f'{label}: built native and checked both Wasm controls', flush=True)
    expected_source = history['generated_source_hashes']['unified/module.c']['sha256']
    if native['baseline']['sources']['module.c'] != expected_source:
        raise ValueError('Baseline native C output differs from archived profile')
    if wasm['baseline']['direct-wasm']['sha256'] != wasm['candidate']['direct-wasm']['sha256']:
        raise AssertionError('Direct Wasm bytes changed')
    if (wasm['baseline']['clang-wasm']['standard_sections_sha256'] !=
            wasm['candidate']['clang-wasm']['standard_sections_sha256']):
        raise AssertionError('Clang Wasm standard sections changed')
    native['c'] = build_native(sources['baseline'], dest/'build'/'c', tools, 'profile_config_reference')
    builds_before = inventory(dest/'build')
    cases = bench.verification_cases()
    oracle_fingerprint = bench.verification_fingerprint()
    checked = {}
    for label, builds in native.items():
        for mode in MODES:
            for data, outcome in cases.items():
                native_call(builds['executables'][mode], data, outcome,
                            'c' if label == 'c' else 'unified', mode)
            checked[f'{label}/{mode}'] = len(cases)
        print(f'{label}: checked {2 * len(cases)} native cases', flush=True)
    final = pins(dest)
    if (final['sources'] != before_sources or final['harness'] != harness or final['builds'] != builds_before or
            final['archives'] != {label: content_pin(info) for label, info in archives.items()} or
            tools_info() != tools or final['workload'] != content_pin(input_info) or
            bench.verification_fingerprint() != oracle_fingerprint):
        raise ValueError('Verification inputs changed')
    report = {'format': 'unified.native-byte-equality.v1', 'verified_utc': utc(),
              'archives': archives, 'tools': tools, 'pins': final,
              'historical_native_module_sha256': expected_source, 'native': native, 'wasm': wasm,
              'input': input_info, 'oracle_fingerprint': oracle_fingerprint,
              'checked_native_cases': checked, 'direct_wasm_byte_equal': True,
              'clang_wasm_standard_sections_equal': True}
    write_json(dest/'verification.json', report)


def render(report):
    samples = report['samples']

    def values(label, phase):
        mode = 'baseline' if phase == 'process' else 'phases'
        return {r['round']: r['process_ns']/1e6 if mode == 'baseline' else r['phase_ns'][phase]/1e6
                for r in samples if r['build'] == label and r['mode'] == mode}

    def cell(xs):
        s = describe(xs)
        return f'{s["median"]:.3f} [{s["min"]:.3f}–{s["max"]:.3f}]'

    def columns(phase):
        baseline, candidate, c_ref = (values(label, phase) for label in BACKENDS)
        difference = cell([baseline[i] - candidate[i] for i in baseline])
        ratio = cell([baseline[i] / candidate[i] for i in baseline])
        return [cell(list(baseline.values())), cell(list(candidate.values())), difference, ratio,
                cell(list(c_ref.values()))]

    labels = {'process': 'Process wall', 'input': 'Input', 'utf8': 'UTF-8',
              'duplicates': 'Duplicate scan', 'fields': 'Field construction', 'growth': 'Table growth'}
    base, candidate = (report['archives'][label]['commit'] for label in REVISIONS)
    checks = sum(report['checked_native_cases'].values())
    lines = [
        '# Native byte-slice equality benchmark', '',
        f'Compared baseline `{base}` with candidate `{candidate}` on the same unique 2,048-entry '
        f'configuration input. {report["rounds"]} paired rounds used shuffled fresh-process runs.', '',
        '| Metric | Baseline ms | Candidate ms | Paired reduction ms | Paired speed ratio | C control ms |',
        '| --- | ---: | ---: | ---: | ---: | ---: |',
        '| ' + ' | '.join([labels['process'], *columns('process')]) + ' |',
        '| ' + ' | '.join([labels['duplicates'], *columns('duplicates')]) + ' |',
        '', '| Other phases | Baseline ms | Candidate ms | C control ms |',
        '| --- | ---: | ---: | ---: |',
    ]
    for phase in PHASES:
        if phase != 'duplicates':
            lines.append('| ' + ' | '.join([labels[phase], *(
                cell(list(values(label, phase).values())) for label in BACKENDS)]) + ' |')
    lines += [
        '', 'Cells show medians and observed min–max. Paired reductions are baseline minus candidate '
        'within each round. Paired ratios divide baseline by candidate within each round.',
        '', 'Process wall includes startup, input, output and cleanup using uninstrumented executables. '
        'Phase times come from separate builds with coarse monotonic clocks and inclusive callees. '
        'The phase scopes leave some work unmeasured, and instrumentation can change optimization.',
        '', f'All {checks:,} native oracle comparisons passed. Both revisions gave the expected result '
        'and consumed the complete input on each Wasm backend. Direct Wasm bytes matched exactly, '
        'and Clang Wasm standard sections matched. Wasm controls were untimed.',
        '', 'The C reference was held fixed as a same-session control. Results are local to this workload '
        'and toolchain. The run used warm, unmanaged caches in a project-only quiet window.',
        '', 'Exact commands, tool identities, source and binary hashes, and all samples are in `raw.json`.', '',
    ]
    return '\n'.join(lines)


def measure(dest, candidate, rounds):
    verification = dest/'verification.json'
    result_path = dest/'raw.json'
    if result_path.exists() or (dest/'report.md').exists():
        raise ValueError(f'Measurement output already exists: {dest}')
    verified_file = file_pin(verification)
    report = json.loads(verification.read_bytes())
    wire, expected = bench.workloads()['large']

    def check_pins():
        if (file_pin(verification) != verified_file or pins(dest) != report['pins'] or
                tools_info() != report['tools'] or input_record(wire, expected) != report['input'] or
                bench.verification_fingerprint() != report['oracle_fingerprint']):
            raise ValueError('Verified inputs, builds or tools changed')

    if (report['format'] != 'unified.native-byte-equality.v1' or
            [report['archives'][label]['commit'] for label in REVISIONS] != [BASELINE, candidate]):
        raise ValueError('Verification does not match the requested revisions')
    check_pins()
    report.update(rounds=rounds, seed=SEED, started_utc=utc(), verification_file=verified_file,
                  platform=platform.platform(), samples=[])
    rng = random.Random(SEED)
    for turn in range(1, rounds + 1):
        jobs = [(label, mode) for label in BACKENDS for mode in MODES]
        rng.shuffle(jobs)
        for label, mode in jobs:
            path = report['native'][label]['executables'][mode]
            metrics = native_call(path, wire, expected, 'c' if label == 'c' else 'unified', mode, measure=True)
            report['samples'].append({'round': turn, 'build': label, 'mode': mode, **metrics})
        print(f'Round {turn}/{rounds} passed', flush=True)
    report['finished_utc'] = utc()
    check_pins()
    report['post_hashes_verified'] = True
    rendered = render(report)
    write_json(result_path, report)
    (dest/'report.md').write_text(rendered)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('verify', 'measure'))
    parser.add_argument('--candidate', required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--samples', type=int, default=9)
    args = parser.parse_args()
    if args.samples < 3:
        parser.error('At least three paired rounds required')
    candidate = revision(args.candidate)
    if candidate == BASELINE:
        parser.error('Candidate and baseline must be distinct commits')
    dest = args.output_dir.resolve()
    if args.action == 'verify':
        verify(dest, candidate)
    else:
        measure(dest, candidate, args.samples)


if __name__ == '__main__':
    main()

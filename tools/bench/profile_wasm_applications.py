"""Matched release Wasm measurements for CI. Timings are advisory.

Each timed sample runs an uninstrumented binary in a fresh Node process.
Instruction classes and hot functions come from a separate oracle-checked
execution of that same binary with block counters.
"""
import argparse
from collections import Counter
from dataclasses import replace
import json
import math
import os
from pathlib import Path
from statistics import median
from types import SimpleNamespace
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from tools.bench import benchmark_programs as programs, wasm_budgets
from tools.profiling import wasm_instruction_profile as profiler

WORKLOADS = ('log-summary', 'group-by', 'config-check', 'kv', 'hash-mix', 'split-once', 'sort')
ENGINES = ('direct-wasm', 'clang-wasm')
PAIRS = 4
PARENT_WORKLOADS = ('sort', 'split-once', 'log-summary', 'group-by')
PARENT_ORDER = ('parent', 'candidate') * 5
DYNAMIC_COLUMNS = {'frame_setup': 'Frame setup', 'sp_get': 'SP reads', 'sp_set': 'SP writes',
                   'call': 'Calls', 'load': 'Loads', 'store': 'Stores', 'copy_bytes': 'Bytes copied',
                   'fill_bytes': 'Bytes filled', 'arithmetic': 'Arithmetic'}


def large_case(workload):
    case, = (c for c in programs.GENERATORS[workload]() if c.name == 'large')
    return replace(case, stderr=case.stderr or b'')


def build(workload, engine, dest):
    source = programs.source_path(workload)
    if engine == 'clang-wasm':
        programs.command([sys.executable, programs.ROOT / 'crank', 'build', source, '--target', 'wasm',
                          '--wasm-backend', 'clang', '--release', '-o', dest / engine], timeout=180)
        return programs.artifact(dest, engine).read_bytes(), None, 0

    # Release modules omit Direct's internal names. Observe the final indices
    # after dead-function removal on the very emitter producing the timed bytes.
    generate = DirectWasmBackend.generate
    names = {}

    def capture(emitter):
        nonlocal stack_global
        result = generate(emitter)
        if emitter.left_out is not None:  # diagnostics-only copy
            return result
        stack_global = emitter.stack_global
        names.update((index, str(name)) for name, index in emitter.functions.items())
        for kind, table in [('helper', emitter.helpers), ('equality', emitter.equalities)]:
            for key, index in table.items():
                names[index] = kind + ':' + ':'.join(map(str, key))
        return result

    stack_global = 0
    with patch.object(DirectWasmBackend, 'generate', capture):
        binary = wasm_budgets.build_release(source)
    if not names:
        raise ValueError(f'{workload}: missing Direct function names')
    path = programs.artifact(dest, engine)
    path.parent.mkdir()
    path.write_bytes(binary)
    return binary, names, stack_global


def direct_sources():
    """Hash Crank sources and project metadata in the workloads and bundled libraries."""
    roots = [programs.ROOT / 'base', programs.ROOT / 'core']
    roots.extend(programs.source_path(name).parent for name in PARENT_WORKLOADS)
    return programs.file_hashes(path for root in roots for pattern in ('*.crk', 'crank.toml', 'crank.lock')
                                for path in root.rglob(pattern))


def build_base(dest, *, direct_only=False):
    """Run in the PR base or first parent checkout. Only the candidate harness measures work."""
    if direct_only:
        dest.mkdir(parents=True, exist_ok=True)
        programs.write_json(dest / 'sources.json', direct_sources())
    workloads = PARENT_WORKLOADS if direct_only else WORKLOADS
    engines = ('direct-wasm',) if direct_only else ENGINES
    for workload in workloads:
        folder = dest / workload
        folder.mkdir(parents=True)
        for engine in engines:
            _, names, stack = build(workload, engine, folder)
            programs.write_json(folder / engine / 'indices.json', {'names': names, 'stack_global': stack})


def base_profile(dest, engine, case):
    indices = json.loads((dest / engine / 'indices.json').read_text())
    names = indices['names']
    if names is not None:
        names = {int(index): name for index, name in names.items()}
    return profile(programs.artifact(dest, engine).read_bytes(), case, names, indices['stack_global'])


def call_graph(functions):
    # Entry counters include indirect and host invocations. Direct edges come
    # only from executed call instructions and can also target host imports.
    graph = []
    for index, row in functions.items():
        if not row['entries']:
            continue
        targets = [{'index': target, 'name': functions.get(target, {}).get('name', f'func[{target}]'),
                    'calls': count} for target, count in row['callees'].most_common() if count]
        graph.append({'index': index, 'name': row['name'], 'entries': row['entries'], 'targets': targets})
    return sorted(graph, key=lambda row: -row['entries'])


def profile(binary, case, names=None, stack_global=0):
    hosted = {'args': case.args, 'files': case.files, 'capture_effects': True} if case.final_files is not None else {}
    run = profiler.run_main(binary, case.data, names=names, stack_global=stack_global, timeout=180, **hosted)
    programs.check_outcome(case, run['status'], run['stdout'], 'instrumented')
    if run['consumed'] != len(case.data):
        raise ValueError('instrumented input not fully read')
    effects = {}
    if hosted:
        if run['stderr'] != case.stderr:
            raise ValueError('instrumented stderr differs from oracle')
        effects['final_files'] = programs.check_files(case, SimpleNamespace(final_files=run['final_files']), 'instrumented')
    rows = profiler.whole_run(run)
    ranked = [dict(index=index, name=row['name'],
                   **{key: int(count) for key, count in row.items() if key != 'name'})
              for index, row in sorted(rows.items(), key=lambda pair: -pair[1]['total'])]
    simd = Counter()
    for function in run['functions'].values():
        simd.update(function.get('simd', {}))
    return {**effects, 'simd_opcodes': {f'0xfd {op:#x}': count for op, count in simd.items()},
            'sha256': programs.digest(binary), 'static': wasm_budgets.static_metrics(binary),
            'dynamic': {key: int(value) for key, value in profiler.totals(rows).items()},
            'call_graph': call_graph(run['functions']),
            'hot_functions': ranked[:15],
            'helpers': [r for r in ranked if r['name'].startswith(('helper:', 'equality:'))]}


def ratios(engines):
    direct, clang = (engines[key]['guest_ms'] for key in ENGINES)
    return [d / c for d, c in zip(direct, clang, strict=True)]


def measure_parent(parent, candidate, case):
    """Use a fresh schedule so the Direct / Clang samples never serve as revision timings."""
    baseline = base_profile(parent, 'direct-wasm', case)
    folders = {'parent': parent, 'candidate': candidate}
    samples = {'parent': [], 'candidate': []}
    for first in PARENT_ORDER:
        second = 'candidate' if first == 'parent' else 'parent'
        for revision in (first, second):
            _, times = programs.execute(folders[revision], 'direct-wasm', case, {'node': 'node'})
            value = times['guest_ms']
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f'{revision}: invalid Direct guest time')
            samples[revision].append(value)
    return {'parent': baseline, 'first': list(PARENT_ORDER), 'guest_ms': samples,
            'paired': programs.paired(samples['parent'], samples['candidate'], programs.SEED)}


def measure(base_modules=None, *, direct_parent=None):
    workloads = {}
    comparisons = {}
    if direct_parent is not None:
        sources = direct_sources()
        if not sources or sources != json.loads((direct_parent / 'sources.json').read_text(encoding='utf-8')):
            raise ValueError('Direct parent and candidate workload or library sources differ')
    for workload in WORKLOADS:
        print(f'Profiling {workload}/large', flush=True)
        case = large_case(workload)
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            engines = {}
            for key in ENGINES:
                binary, names, stack = build(workload, key, dest)
                result = dict(profile(binary, case, names, stack), guest_ms=[])
                if base_modules is not None:
                    result['base'] = base_profile(base_modules / workload, key, case)
                    result['instruction_delta'] = result['dynamic']['total'] - result['base']['dynamic']['total']
                if case.final_files is not None:
                    result['timed_final_files'] = []
                engines[key] = result
            for i in range(PAIRS):
                for key in ENGINES if i % 2 == 0 else reversed(ENGINES):
                    # execute verifies consumption, status, stdout and stderr.
                    outcome, times = programs.execute(dest, key, case, {'node': 'node'})
                    if case.final_files is not None:
                        engines[key]['timed_final_files'].append(outcome['final_files'])
                    value = times['guest_ms']
                    if not math.isfinite(value) or value <= 0:
                        raise ValueError(f'{workload}/{key}: invalid guest time')
                    engines[key]['guest_ms'].append(value)
            workloads[workload] = {'input': case.metadata(), 'engines': engines,
                                   'guest_ratios': ratios(engines)}
            if direct_parent is not None and workload in PARENT_WORKLOADS:
                comparisons[workload] = measure_parent(direct_parent / workload, dest, case)
    report = {'matched_base': base_modules is not None, 'workloads': workloads, 'simd_model': profiler.DEFAULT_SIMD_MODEL,
              'node_flags': programs.NODE_FLAGS, 'first_engine': [ENGINES[i % 2] for i in range(PAIRS)]}
    if direct_parent is not None:
        report['direct_parent'] = comparisons
        report['direct_source_sha256'] = sources
    return report


def validate_profile(result):
    counts = result['dynamic']
    graph = result['call_graph']
    if (len(result['sha256']) != 64 or not result['hot_functions']
            or not isinstance(result['helpers'], list)
            or any(result['static'][k] <= 0 for k in ('module_bytes', 'code_bytes', 'instructions'))
            or any(type(counts[k]) is not int or counts[k] < 0 for k in (*profiler.CLASSES, 'copy_bytes', 'fill_bytes'))
            or counts['total'] <= 0 or counts['total'] != sum(counts[k] for k in profiler.CLASSES)
            or not graph or sum(row['entries'] for row in graph) != counts['entries']
            or any(edge['calls'] <= 0 for row in graph for edge in row['targets'])):
        raise ValueError('incomplete instruction profile')


def validate_kv(metadata, result, matched):
    store = programs.KV_STORE
    expected = metadata['expected_final_files']
    if (metadata['args'] != [store, 'batch'] or metadata['expected_status'] != 0
            or metadata['expected_stderr'] != '' or set(metadata['files']) != {store}
            or set(expected) != {store} or len(expected[store]) != 64
            or metadata['files'] == expected or len(metadata['files'][store]) != 64
            or metadata['expected_stdout']['bytes'] <= 0 or len(metadata['expected_stdout']['sha256']) != 64
            or result['final_files'] != expected or result['timed_final_files'] != [expected] * PAIRS
            or (matched and result['base']['final_files'] != expected)):
        raise ValueError('missing or inconsistent KV file evidence')


def validate_parent(report):
    comparisons = report['direct_parent']
    sources = report['direct_source_sha256']
    if (not isinstance(sources, dict) or not sources
            or any(not isinstance(value, str) or len(value) != 64 for value in sources.values())):
        raise ValueError('missing Direct source hashes')
    if report['matched_base'] or set(comparisons) != set(PARENT_WORKLOADS):
        raise ValueError('expected a manual Direct comparison of all four workloads')
    for workload, row in comparisons.items():
        validate_profile(row['parent'])
        samples = row['guest_ms']
        if (row['first'] != list(PARENT_ORDER) or set(samples) != {'parent', 'candidate'}
                or any(len(values) != len(PARENT_ORDER) for values in samples.values())
                or any(type(t) not in (int, float) or not math.isfinite(t) or t <= 0
                       for values in samples.values() for t in values)):
            raise ValueError(f'{workload}: invalid Direct revision samples')
        paired = programs.paired(samples['parent'], samples['candidate'], programs.SEED)
        if row['paired'] != paired or any(not math.isfinite(r) or r <= 0 for r in paired['ratios']):
            raise ValueError(f'{workload}: inconsistent Direct revision ratios')


def validate(report):
    """Reject partial evidence before publishing a comparison."""
    try:
        if set(report['workloads']) != set(WORKLOADS):
            raise ValueError('incomplete workloads')
        if 'direct_parent' in report:
            validate_parent(report)
        for workload, row in report['workloads'].items():
            engines = row['engines']
            if (set(engines) != set(ENGINES) or row['input']['bytes'] <= 0
                    or len(row['input']['sha256']) != 64):
                raise ValueError(f'{workload}: missing engine or input')
            for key, result in engines.items():
                validate_profile(result)
                if workload == 'kv':
                    validate_kv(row['input'], result, report['matched_base'])
                if report['matched_base']:
                    validate_profile(result['base'])
                    delta = result['dynamic']['total'] - result['base']['dynamic']['total']
                    if result['instruction_delta'] != delta:
                        raise ValueError(f'{workload}/{key}: inconsistent instruction delta')
                if (len(result['guest_ms']) != PAIRS
                        or any(t <= 0 or not math.isfinite(t) for t in result['guest_ms'])):
                    raise ValueError(f'{workload}/{key}: incomplete timings')
            if row['guest_ratios'] != ratios(engines):
                raise ValueError(f'{workload}: inconsistent guest ratios')
    except (KeyError, TypeError) as exc:
        raise ValueError(f'incomplete profile: {exc}') from exc


def parent_summary(report):
    lines = ['', '### Direct Wasm against the first parent', '',
             'Both compilers build the candidate workload and libraries. Ten new guest pairs per workload. '
             'Ratios divide candidate by parent within each pair. '
             'Below 1 favors the candidate. Each order has five pairs. The 95% bootstrap interval '
             'estimates the median ratio on this host.', '',
             '| Workload | Parent ms | Candidate ms | Ratio | 95% interval | Parent first | Candidate first | '
             'Candidate faster | Same module | Byte change | Instruction change |',
             '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for workload in PARENT_WORKLOADS:
        row = report['direct_parent'][workload]
        candidate = report['workloads'][workload]['engines']['direct-wasm']
        same = 'yes' if candidate['sha256'] == row['parent']['sha256'] else 'no'
        size = candidate['static']['module_bytes'] - row['parent']['static']['module_bytes']
        instructions = candidate['dynamic']['total'] - row['parent']['dynamic']['total']
        samples, paired = row['guest_ms'], row['paired']
        low, high = paired['interval95']
        ratios = paired['ratios']
        lines.append(f"| {workload} | {median(samples['parent']):.2f} | {median(samples['candidate']):.2f} | "
                     f"{paired['median_ratio']:.3f} | {low:.3f}–{high:.3f} | "
                     f"{median(ratios[::2]):.3f} | {median(ratios[1::2]):.3f} | "
                     f"{paired['candidate_faster_rounds']}/{len(ratios)} | {same} | {size:+d} | {instructions:+d} |")
    return lines


def summary(report):
    lines = ['## Large Wasm workloads', '',
             'Guest time is the median of four fresh instances. Ratios are median paired Direct / Clang times.',
             'Instruction counts are from separate instrumented runs. Helpers use Direct emitter names only.', '',
             'KV includes file access and sync. Each run starts from the same store and checks the final directory.', '',
             '| Workload | Engine | Guest ms | Ratio | Module bytes | Executed instructions | Calls | Top function |',
             '|---|---|---:|---:|---:|---:|---:|---|']
    for workload, row in report['workloads'].items():
        for key, result in row['engines'].items():
            ratio = f"{median(row['guest_ratios']):.3f}" if key == 'direct-wasm' else ''
            top = result['hot_functions'][0]['name'].replace('|', '&#124;')
            lines.append(f"| {workload} | {key} | {median(result['guest_ms']):.2f} | {ratio} | "
                         f"{result['static']['module_bytes']} | {result['dynamic']['total']} | "
                         f"{result['dynamic']['call']} | `{top}` |")
    if 'direct_parent' in report:
        lines.extend(parent_summary(report))
    if report['matched_base']:
        lines.extend(['', '### Executed instructions on identical inputs', '',
                      '| Workload | Engine | Base | Candidate | Change |',
                      '|---|---|---:|---:|---:|'])
        for workload, row in report['workloads'].items():
            for key, result in row['engines'].items():
                lines.append(f"| {workload} | {key} | {result['base']['dynamic']['total']} | "
                             f"{result['dynamic']['total']} | {result['instruction_delta']:+d} |")
    lines.extend(['', '### Frame, memory and arithmetic counts', '',
                  'Counts cover the entire guest execution. Frame setup counts instructions in recognized '
                  'prologues. SP reads and writes count subsequent stack-pointer operations. '
                  'Loads and stores include application data. Byte counts cover memory.copy and memory.fill only.'])
    if report['matched_base']:
        lines.append('Parentheses show nonzero changes from the same engine on the PR base.')
    lines.extend(['', '| Workload | Engine | ' + ' | '.join(DYNAMIC_COLUMNS.values()) + ' |',
                  '|---|---|' + '---:|' * len(DYNAMIC_COLUMNS)])
    for workload, row in report['workloads'].items():
        for key, result in row['engines'].items():
            cells = []
            for counter in DYNAMIC_COLUMNS:
                value = result['dynamic'][counter]
                cell = str(value)
                if report['matched_base']:
                    delta = value - result['base']['dynamic'][counter]
                    if delta:
                        cell += f' ({delta:+d})'
                cells.append(cell)
            lines.append(f'| {workload} | {key} | ' + ' | '.join(cells) + ' |')
    return '\n'.join(lines) + '\n'


def compiler_work():
    """Report compiler counts separately from the timed guest runs."""
    from tools.profiling import wasm_rewrite_profile
    workloads = {}
    for name in PARENT_WORKLOADS:
        source = programs.source_path(name)
        modes = workloads[name] = {}
        for mode, traps in (('plain', False), ('trap_reports', True)):
            modes[mode] = wasm_rewrite_profile.observe(
                lambda: wasm_budgets.build_direct(source, trap_reports=traps), compare_pruning=True)
    return {'format': 'crank.wasm-compiler-work.v1', 'workloads': workloads}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--compiler-work', action='store_true')
    modes.add_argument('--build-base', action='store_true')
    modes.add_argument('--base-modules', type=Path)
    modes.add_argument('--build-direct-parent', action='store_true')
    modes.add_argument('--direct-parent-modules', type=Path)
    args = parser.parse_args()
    out = args.output_dir
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        parser.error('run via the Wasm application evidence workflow')
    if ((args.build_direct_parent or args.direct_parent_modules)
            and os.environ.get('GITHUB_EVENT_NAME') != 'workflow_dispatch'):
        parser.error('Direct parent comparison requires manual dispatch')
    if args.compiler_work:
        report = compiler_work()
        out.mkdir(parents=True, exist_ok=True)
        programs.write_json(out / 'compiler-work.json', report)
        return
    if args.build_base or args.build_direct_parent:
        build_base(out, direct_only=args.build_direct_parent)
        return
    report = measure(args.base_modules, direct_parent=args.direct_parent_modules)
    validate(report)
    out.mkdir(parents=True, exist_ok=True)
    programs.write_json(out / 'profiles.json', report)
    (out / 'summary.md').write_text(summary(report))


if __name__ == '__main__':
    main()

"""Matched release Wasm measurements for CI. Timings are advisory.

Each timed sample runs an uninstrumented binary in a fresh Node process.
Instruction classes and hot functions come from a separate oracle-checked
execution of that same binary with block counters.
"""
import argparse
from collections import Counter
from dataclasses import replace
import math
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from tools.bench import benchmark_programs as programs, wasm_budgets
from tools.profiling import wasm_instruction_profile as profiler

WORKLOADS = ('log-summary', 'group-by', 'config-check')
ENGINES = ('direct-wasm', 'clang-wasm')
PAIRS = 4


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


def profile(binary, case, names=None, stack_global=0):
    run = profiler.run_main(binary, case.data, names=names, stack_global=stack_global, timeout=180)
    programs.check_outcome(case, run['status'], run['stdout'], 'instrumented')
    if run['consumed'] != len(case.data):
        raise ValueError('instrumented input not fully read')
    rows = profiler.whole_run(run)
    ranked = [dict(index=index, name=row['name'],
                   **{key: int(count) for key, count in row.items() if key != 'name'})
              for index, row in sorted(rows.items(), key=lambda pair: -pair[1]['total'])]
    simd = Counter()
    for function in run['functions'].values():
        simd.update(function.get('simd', {}))
    return {'simd_opcodes': {f'0xfd {op:#x}': count for op, count in simd.items()},
            'sha256': programs.digest(binary), 'static': wasm_budgets.static_metrics(binary),
            'dynamic': {key: int(value) for key, value in profiler.totals(rows).items()},
            'hot_functions': ranked[:15],
            'helpers': [r for r in ranked if r['name'].startswith(('helper:', 'equality:'))]}


def ratios(engines):
    direct, clang = (engines[key]['guest_ms'] for key in ENGINES)
    return [d / c for d, c in zip(direct, clang, strict=True)]


def measure():
    workloads = {}
    for workload in WORKLOADS:
        print(f'Profiling {workload}/large', flush=True)
        case = large_case(workload)
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder)
            engines = {}
            for key in ENGINES:
                binary, names, stack = build(workload, key, dest)
                engines[key] = dict(profile(binary, case, names, stack), guest_ms=[])
            for i in range(PAIRS):
                for key in ENGINES if i % 2 == 0 else reversed(ENGINES):
                    # execute verifies consumption, status, stdout and stderr.
                    _, times = programs.execute(dest, key, case, {'node': 'node'})
                    value = times['guest_ms']
                    if not math.isfinite(value) or value <= 0:
                        raise ValueError(f'{workload}/{key}: invalid guest time')
                    engines[key]['guest_ms'].append(value)
            workloads[workload] = {'input': case.metadata(), 'engines': engines,
                                   'guest_ratios': ratios(engines)}
    return {'workloads': workloads, 'simd_model': profiler.DEFAULT_SIMD_MODEL,
            'node_flags': programs.NODE_FLAGS, 'first_engine': [ENGINES[i % 2] for i in range(PAIRS)]}


def validate(report):
    """Reject partial evidence before publishing a comparison."""
    try:
        if set(report['workloads']) != set(WORKLOADS):
            raise ValueError('incomplete workloads')
        for workload, row in report['workloads'].items():
            engines = row['engines']
            if (set(engines) != set(ENGINES) or row['input']['bytes'] <= 0
                    or len(row['input']['sha256']) != 64):
                raise ValueError(f'{workload}: missing engine or input')
            for key, result in engines.items():
                counts = result['dynamic']
                if (len(result['sha256']) != 64 or not result['hot_functions']
                        or not isinstance(result['helpers'], list)
                        or any(result['static'][k] <= 0 for k in ('module_bytes', 'code_bytes', 'instructions'))
                        or counts['total'] <= 0 or counts['total'] != sum(counts[k] for k in profiler.CLASSES)
                        or len(result['guest_ms']) != PAIRS
                        or any(t <= 0 or not math.isfinite(t) for t in result['guest_ms'])):
                    raise ValueError(f'{workload}/{key}: incomplete profile')
            if row['guest_ratios'] != ratios(engines):
                raise ValueError(f'{workload}: inconsistent guest ratios')
    except (KeyError, TypeError) as exc:
        raise ValueError(f'incomplete profile: {exc}') from exc


def summary(report):
    lines = ['## Large Wasm workloads', '',
             'Guest time is the median of four fresh instances. Ratios are median paired Direct / Clang times.',
             'Instruction counts are from separate instrumented runs. Helpers use Direct emitter names only.', '',
             '| Workload | Engine | Guest ms | Ratio | Module bytes | Executed instructions | Calls | Top function |',
             '|---|---|---:|---:|---:|---:|---:|---|']
    for workload, row in report['workloads'].items():
        for key, result in row['engines'].items():
            ratio = f"{median(row['guest_ratios']):.3f}" if key == 'direct-wasm' else ''
            top = result['hot_functions'][0]['name'].replace('|', '&#124;')
            lines.append(f"| {workload} | {key} | {median(result['guest_ms']):.2f} | {ratio} | "
                         f"{result['static']['module_bytes']} | {result['dynamic']['total']} | "
                         f"{result['dynamic']['call']} | `{top}` |")
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    out = parser.parse_args().output_dir
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        parser.error('run via the Wasm application evidence workflow')
    report = measure()
    validate(report)
    out.mkdir(parents=True, exist_ok=True)
    programs.write_json(out / 'profiles.json', report)
    (out / 'summary.md').write_text(summary(report))


if __name__ == '__main__':
    main()

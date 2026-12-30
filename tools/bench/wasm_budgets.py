#!/usr/bin/env python3
"""Absolute, checked-in budgets for Direct Wasm size and executed work.

    python3 tools/bench/wasm_budgets.py check                       # build, run, compare
    python3 tools/bench/wasm_budgets.py check --only 'json/*'       # a subset
    python3 tools/bench/wasm_budgets.py measure -o now.json         # measurement only
    python3 tools/bench/wasm_budgets.py check --measured now.json   # comparison only
    python3 tools/bench/wasm_budgets.py record                      # accept new baselines

bench_changed.py compares two trees, so small accepted rises can add up over
many changes. These baselines are absolute: they move only when a change edits
benchmarks/wasm-budgets/budgets.json, where a reviewer sees it.

Every workload is an existing tools/bench fixture with its own oracle: a case
of benchmark_programs.GENERATORS ("program") or a row of
bench_changed.MAIN_WORKLOADS ("main"). Its Direct Wasm release module is the
one "crank build --target wasm --wasm-backend direct --release" writes.

static    properties of the module's bytes; nothing is executed. module_bytes,
          code_bytes and data_bytes are the file and its code and data section
          payloads; functions counts defined functions; instructions counts
          instructions as written (dead code, else and end left out).
dynamic   counts of one whole run of main, start-up included, from
          wasm_instruction_profile.run_main(): executed instructions, their
          op_weight, calls, loads, stores, copy_bytes and fill_bytes. cost is
          bench_changed.executed_cost() of them. They are counts, not times.
advisory  wall-clock times, with --timings only. Never compared or recorded.

max_increase_percent names the gated metrics and how far each may rise above
its baseline. The other metrics explain a failure and are not gated: a change
that trades inline stores for one memory.copy raises copy_bytes but may lower
cost. A baseline of 0 allows no rise.

Each program runs twice; output that differs from the oracle, or counts that
differ between the runs, is an error and not a measurement.

Exit status: 0 within budget, 1 over budget (or, with --ratchet, a baseline
that is out of date), 2 no valid comparison.
"""
from __future__ import annotations

import argparse
from fractions import Fraction
import fnmatch
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import _compile_path_owned
from tools.bench import bench_changed, benchmark_programs
from tools.profiling import wasm_instruction_profile as profiler

ROOT = Path(__file__).resolve().parents[2]
BUDGETS = ROOT / 'benchmarks/wasm-budgets/budgets.json'
FORMAT = 'crank.wasm-budgets.v1'
MEASUREMENT = 'crank.wasm-budgets.measurement.v1'
METRICS = {
    'static': ('module_bytes', 'code_bytes', 'data_bytes', 'functions', 'instructions'),
    'dynamic': ('cost', 'instructions', 'op_weight', 'calls', 'loads', 'stores', 'copy_bytes', 'fill_bytes'),
}
CODE, DATA = 10, 11  # Wasm section identifiers


class BudgetError(ValueError):
    """The budgets or the measurement cannot support a comparison."""


# ---------------------------------------------------------------- workloads

def program_cases(workload, size):
    """The workload's cases without the inputs larger than size.

    Generators pair SIZES with their parameters in order, so a shorter SIZES
    leaves the remaining cases as they are. The medium and large Python oracles
    of all programs take about 45 s, which no small budget needs. The recorded
    input digest rejects any case that would differ.
    """
    sizes = benchmark_programs.SIZES
    if size not in sizes:
        return benchmark_programs.GENERATORS[workload]()
    benchmark_programs.SIZES = sizes[:sizes.index(size) + 1]
    try:
        return benchmark_programs.GENERATORS[workload]()
    finally:
        benchmark_programs.SIZES = sizes


def fixture(kind, name):
    """(source, case) of an existing fixture; the case holds its input and oracle."""
    if kind == 'program':
        workload, _, size = name.partition('/')
        if workload in benchmark_programs.GENERATORS:
            for case in program_cases(workload, size):
                if case.name == size:
                    return benchmark_programs.source_path(workload), case
    elif kind == 'main':
        for label, source, stdin, expected in bench_changed.MAIN_WORKLOADS:
            if label == name:
                return ROOT / source, benchmark_programs.Case(label, stdin, expected)
    raise BudgetError(f'{kind} {name}: no such fixture')


def input_digest(case):
    """Identity of everything the program reads, so budgets never outlive their input."""
    found = hashlib.sha256()
    parts = [case.data, *(str(arg).encode() for arg in case.args)]
    for name, content in case.files:
        parts += [name.encode(), content]
    for part in (str(len(case.args)).encode(), *parts):
        found.update(len(part).to_bytes(8, 'little') + part)
    return found.hexdigest()


def model():
    """What the executed counts mean; counts of two models are not comparable."""
    weights = json.dumps(sorted(profiler.OP_WEIGHTS.items())).encode()
    return {'simd_model': profiler.DEFAULT_SIMD_MODEL, 'op_weights_sha256': hashlib.sha256(weights).hexdigest(),
            'bytes_per_instruction': bench_changed.BYTES_PER_INSTRUCTION}


# ---------------------------------------------------------------- measurement

def build_release(source):
    """The module.wasm bytes of a Direct Wasm --release build, as crank.py makes it."""
    return build_direct(source, trap_reports=False)


def build_direct(source, *, trap_reports):
    """Build the same checked source in release or hosted trap-reporting mode."""
    def compiled(implicit_modules=()):
        checker, diagnostics, _ = _compile_path_owned(source, implicit_modules, None, 'wasm')
        if diagnostics:
            raise BudgetError(f'{source}: {diagnostics[0].code} {diagnostics[0].message}')
        checker.include_tests = False
        return checker

    checker = compiled()
    if checker.printed_float_widths:
        checker = compiled((direct_wasm.FLOAT_FORMATTER_MODULE,))
    with tempfile.TemporaryDirectory() as folder:
        direct_wasm.build(checker, folder, _owned_lowering=True, recompile=compiled,
                          build_facts=not trap_reports, trap_reports=trap_reports)
        return (Path(folder) / 'module.wasm').read_bytes()


def static_metrics(binary):
    sizes = {}
    for identifier, payload in profiler.sections(binary):
        sizes[identifier] = sizes.get(identifier, 0) + len(payload)
    _, blocks, functions = profiler.instrument(binary)
    return {'module_bytes': len(binary), 'code_bytes': sizes.get(CODE, 0), 'data_bytes': sizes.get(DATA, 0),
            'functions': len(functions), 'instructions': sum(sum(block['classes'].values()) for block in blocks)}


def dynamic_metrics(binary, case):
    run = profiler.run_main(binary, case.data, args=case.args, files=case.files)
    if (run['status'], run['stdout'], run['consumed']) != (case.status, case.stdout, len(case.data)):
        raise BudgetError(f"output differs from the oracle: status {run['status']}, consumed {run['consumed']} "
                          f"of {len(case.data)}, stdout {run['stdout'][:80]!r}")
    found = {name: int(value) for name, value in profiler.totals(profiler.whole_run(run)).items()}
    parts = [found[name] for name in ('total', 'op_weight', 'copy_bytes', 'fill_bytes')]
    return {'cost': bench_changed.executed_cost(*parts), 'instructions': found['total'],
            'op_weight': found['op_weight'], 'calls': found['call'], 'loads': found['load'],
            'stores': found['store'], 'copy_bytes': found['copy_bytes'], 'fill_bytes': found['fill_bytes']}


def measure(workloads, timings=False):
    """Measure {id: {'program' or 'main': fixture name}}."""
    rows, advisory = {}, {}
    for name, entry in workloads.items():
        kind = 'program' if 'program' in entry else 'main'
        source, case = fixture(kind, entry[kind])
        try:
            started = time.perf_counter()
            binary = build_release(source)
            built = time.perf_counter()
            dynamic = dynamic_metrics(binary, case)
            ran = time.perf_counter()
            if dynamic_metrics(binary, case) != dynamic:
                raise BudgetError('two runs executed different work')
            static = static_metrics(binary)
        except (Fault, ValueError, RuntimeError, NotImplementedError) as error:
            raise BudgetError(f'{name}: {error}') from error
        rows[name] = {'input_sha256': input_digest(case), 'static': static, 'dynamic': dynamic}
        advisory[name] = {'build_ms': round((built - started) * 1e3, 1), 'node_run_ms': round((ran - built) * 1e3, 1)}
    found = {'format': MEASUREMENT, 'model': model(), 'workloads': rows}
    return {**found, 'advisory': advisory} if timings else found


# ---------------------------------------------------------------- data files

def _unique(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise BudgetError('duplicate key in JSON object')
    return found


def _number(value):
    return type(value) in (int, float) and 0 <= value < float('inf')


def _load(path, expected):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_unique)
    except (OSError, ValueError) as error:
        raise BudgetError(f'{path}: {error}') from error
    if not isinstance(data, dict) or data.get('format') != expected:
        raise BudgetError(f'{path}: expected format {expected}')
    return data


def _check_rows(path, data, fixtures):
    if not isinstance(data.get('model'), dict) or not isinstance(data.get('workloads'), dict) or not data['workloads']:
        raise BudgetError(f'{path}: needs a model and at least one workload')
    for name, row in data['workloads'].items():
        keys = {'input_sha256', *METRICS}
        kinds = set(row) - keys if isinstance(row, dict) else set()
        if not isinstance(row, dict) or not keys <= set(row) or (
                kinds not in ({'program'}, {'main'}) if fixtures else kinds):
            raise BudgetError(f'{path}: {name}: wrong fields')
        for group, metrics in METRICS.items():
            values = row[group]
            if not isinstance(values, dict) or set(values) != set(metrics) or not all(map(_number, values.values())):
                raise BudgetError(f'{path}: {name}: {group} needs a count for each of {", ".join(metrics)}')


def load_budgets(path=BUDGETS):
    data = _load(path, FORMAT)
    if set(data) != {'format', 'model', 'max_increase_percent', 'workloads'}:
        raise BudgetError(f'{path}: wrong top-level fields')
    allowed = data['max_increase_percent']
    if not isinstance(allowed, dict) or set(allowed) != set(METRICS):
        raise BudgetError(f'{path}: max_increase_percent needs static and dynamic')
    for group, limits in allowed.items():
        if not isinstance(limits, dict) or not limits or not set(limits) <= set(METRICS[group]) \
                or not all(map(_number, limits.values())):
            raise BudgetError(f'{path}: max_increase_percent {group} needs percentages of known metrics')
    _check_rows(path, data, fixtures=True)
    return data


def load_measurement(path):
    data = _load(path, MEASUREMENT)
    _check_rows(path, data, fixtures=False)
    return data


def select(budgets, patterns):
    """The budgets limited to workloads that match a pattern; every pattern must match."""
    if not patterns:
        return budgets
    chosen = set()
    for pattern in patterns:
        found = fnmatch.filter(budgets['workloads'], pattern)
        if not found:
            raise BudgetError(f'--only {pattern}: no budgeted workload')
        chosen.update(found)
    return {**budgets, 'workloads': {name: row for name, row in budgets['workloads'].items() if name in chosen}}


# ---------------------------------------------------------------- comparison

def compare(budgets, measured):
    """One row per gated metric. Integer and eighth-exact arithmetic, no rounding of a verdict."""
    if measured['model'] != budgets['model']:
        raise BudgetError('the counting model changed, so executed counts are not comparable; record new baselines')
    expected, actual = budgets['workloads'], measured['workloads']
    if set(expected) != set(actual):
        raise BudgetError('budgeted and measured workloads differ: ' + ', '.join(sorted(set(expected) ^ set(actual))))
    rows = []
    for group in METRICS:
        for name, budget in expected.items():
            if budget['input_sha256'] != actual[name]['input_sha256']:
                raise BudgetError(f'{name}: the fixture input changed; record a new baseline')
            for metric, percent in budgets['max_increase_percent'][group].items():
                base, now = Fraction(budget[group][metric]), Fraction(actual[name][group][metric])
                slack = base * Fraction(str(percent)) / 100
                rows.append({'kind': group, 'workload': name, 'metric': metric, 'baseline': budget[group][metric],
                             'actual': actual[name][group][metric], 'limit': float(base + slack),
                             'passed': now <= base + slack, 'stale': now < base - slack})
    return rows


def change(base, now):
    return f'{(now / base - 1) * 100:+.2f}%' if base else ('+0.00%' if now == base else 'from 0')


def render(rows, budgets, measured, verbose=False):
    lines = []
    for group, title in (('static', 'static: module bytes, nothing executed'),
                         ('dynamic', 'dynamic: executed work of one run, not time')):
        chosen = [row for row in rows if row['kind'] == group]
        lines += [title] + [
            f"  {'ok' if row['passed'] else 'OVER':5}{row['workload']:26}{row['metric']:14}"
            f"{row['baseline']:>14,} -> {row['actual']:>14,}  {change(row['baseline'], row['actual']):>9}"
            f"  limit {row['limit']:,.2f}" + ('  (baseline out of date)' if row['stale'] else '')
            for row in chosen if verbose or row['stale'] or not row['passed'] or row['baseline'] != row['actual']]
        same = sum(row['baseline'] == row['actual'] for row in chosen)
        lines.append(f"  {len(chosen)} gated, {same} unchanged, {sum(not row['passed'] for row in chosen)} over budget")
    for group, name in dict.fromkeys((row['kind'], row['workload']) for row in rows if not row['passed']):
        base, now = budgets['workloads'][name][group], measured['workloads'][name][group]
        lines.append(f'{name} {group} detail: ' + (', '.join(
            f'{metric} {base[metric]:,} -> {now[metric]:,}' for metric in METRICS[group] if base[metric] != now[metric])))
    for name, times in measured.get('advisory', {}).items():
        lines.append(f"advisory {name}: build {times['build_ms']} ms, node run {times['node_run_ms']} ms (not gated)")
    return '\n'.join(lines)


def recorded(budgets, measured):
    """The budgets with every measured baseline replaced; limits and fixtures stay."""
    if measured['model'] != budgets['model'] and set(measured['workloads']) != set(budgets['workloads']):
        raise BudgetError('the counting model changed; record every workload, not a subset')
    workloads = dict(budgets['workloads'])
    for name, row in measured['workloads'].items():
        if name not in workloads:
            raise BudgetError(f'{name}: not in the budgets; add its fixture there first')
        workloads[name] = {**workloads[name], **row}
    return {**budgets, 'model': measured['model'], 'workloads': workloads}


def _write(path, data):
    Path(path).write_text(json.dumps(data, indent=1) + '\n', encoding='utf-8')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('check', 'measure', 'record'))
    parser.add_argument('--budgets', type=Path, default=BUDGETS, help='budget file (default: the checked-in one)')
    parser.add_argument('--only', action='append', metavar='GLOB', help='limit to matching workload ids; repeatable')
    parser.add_argument('--measured', type=Path, metavar='JSON', help='check, record: use this measurement instead of measuring')
    parser.add_argument('--timings', action='store_true', help='also show wall-clock times; never gated')
    parser.add_argument('--ratchet', action='store_true', help='check: also fail when a metric beats its baseline by more than its percentage')
    parser.add_argument('--json', action='store_true', help='check: print the comparison as JSON')
    parser.add_argument('--verbose', action='store_true', help='check: also list unchanged metrics')
    parser.add_argument('-o', '--output', type=Path, help='measure: write here instead of stdout')
    args = parser.parse_args(argv)
    for option, commands in (('measured', ('check', 'record')), ('ratchet', ('check',)), ('json', ('check',)),
                             ('verbose', ('check',)), ('output', ('measure',))):
        if getattr(args, option) and args.command not in commands:
            parser.error(f'--{option} applies to {" and ".join(commands)}')
    if args.timings and args.measured:
        parser.error('--timings needs a new measurement')
    try:
        everything = load_budgets(args.budgets)
        budgets = select(everything, args.only)
        if args.measured:
            measured = load_measurement(args.measured)
            if args.only:
                measured['workloads'] = {name: row for name, row in measured['workloads'].items()
                                         if name in budgets['workloads']}
        else:
            measured = measure(budgets['workloads'], args.timings)
        if args.command == 'measure':
            if args.output: _write(args.output, measured)
            else: print(json.dumps(measured, indent=1))
            return 0
        if args.command == 'record':
            updated = recorded(everything, measured)
            for name, row in measured['workloads'].items():
                for group, limits in everything['max_increase_percent'].items():
                    for metric in limits:
                        old, new = everything['workloads'][name][group][metric], row[group][metric]
                        if old != new: print(f'{name} {group} {metric}: {old:,} -> {new:,} ({change(old, new)})')
            _write(args.budgets, updated)
            return 0
        rows = compare(budgets, measured)
    except (BudgetError, OSError) as error:
        print(f'wasm budgets: {error}', file=sys.stderr)
        return 2
    failed = any(not row['passed'] or args.ratchet and row['stale'] for row in rows)
    print(json.dumps({'passed': not failed, 'rows': rows}, indent=1) if args.json
          else render(rows, budgets, measured, args.verbose))
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())

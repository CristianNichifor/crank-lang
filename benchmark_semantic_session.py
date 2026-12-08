"""Checked persistent-session versus fresh frontend/lowering experiment.

Verification and timing use the same absolute generated source paths. Timings
cover compile operations, not emission, execution, process startup or CLI builds.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import resource
import shutil
import statistics
import subprocess
import sys
import time

import benchmark_scalability as scaling

ROOT = Path(__file__).resolve().parent
SIZES = scaling.SIZES
ARMS = ('session', 'fresh')
SCENARIOS = scaling.EDIT_SCENARIOS
FORMAT = 'unified.semantic-session-benchmark.v1'
RSS_SCOPE = ('Whole worker process cumulative high-water RSS, including bootstrap, '
             'all compile scenarios, retained snapshot/returned IR and post-call '
             'canonical verification; not isolated per-call or cache-only memory.')


def stats(values):
    if not values:
        raise ValueError('No observations')
    return {'median': statistics.median(values), 'min': min(values), 'max': max(values)}


def canonical_ir_sha256(ir):
    """Stream complete supported IR graphs, preserving aliases without repr.

    Object numbers follow deterministic sorted-field traversal. Active backedges
    fail closed; repeated completed objects emit references rather than duplicate
    potentially large subgraphs. No semantic/dynamic record fields are omitted.
    """
    from affine import Affine
    from frontend import Node, Token, Ty
    from ir import ProgramIR
    allowed = (ProgramIR, Node, Token, Ty, Affine)
    digest = hashlib.sha256()
    seen, active = {}, set()

    def emit(value):
        data = value.encode('utf-8')
        digest.update(str(len(data)).encode('ascii') + b':' + data)

    def key(value):
        if value is None or type(value) in (str, int, bool):
            return [type(value).__name__, value]
        if type(value) is float and math.isfinite(value):
            return ['float', value.hex()]
        if type(value) is bytes:
            return ['bytes', value.hex()]
        if type(value) is tuple:
            return ['tuple', [key(v) for v in value]]
        if type(value) is frozenset:
            return ['frozenset', sorted((key(v) for v in value), key=encoded_key)]
        if type(value) in (Ty, Affine):
            return [type(value).__name__, [[k, key(v)] for k, v in sorted(vars(value).items())]]
        raise TypeError('Unsupported canonical key: ' + type(value).__name__)

    def encoded_key(value):
        return json.dumps(value, separators=(',', ':'), ensure_ascii=True)

    def visit(value):
        if value is None or type(value) in (str, int, bool, bytes, float, Ty, Affine):
            emit(encoded_key(key(value)))
            return
        if type(value) in (tuple, frozenset):
            try:
                immutable = key(value)
            except TypeError:
                pass  # Mutable descendants still participate in graph aliases.
            else:
                emit(encoded_key(immutable))
                return
        if type(value) not in allowed + (dict, list, tuple, set, frozenset):
            raise TypeError('Unsupported IR field: ' + type(value).__name__)
        identity = id(value)
        if identity in active:
            raise ValueError('Cycle in canonical IR graph')
        if identity in seen:
            emit('ref'); emit(str(seen[identity]))
            return
        seen[identity] = len(seen)
        active.add(identity)
        emit(type(value).__name__); emit(str(seen[identity]))
        if type(value) in allowed:
            visit(vars(value))
        elif type(value) is dict:
            emit(str(len(value)))
            for k in sorted(value, key=lambda k: encoded_key(key(k))):
                visit(k); visit(value[k])
        else:
            emit(str(len(value)))
            items = sorted(value, key=lambda k: encoded_key(key(k))) if type(value) in (set, frozenset) else value
            for child in items:
                visit(child)
        active.remove(identity)

    visit(ir)
    return digest.hexdigest()


def pins():
    result = scaling.pins()
    result['sources'][Path(__file__).name] = scaling.sha256(Path(__file__).read_bytes())
    return result


def _require_clean_checkout():
    status = scaling.command(['git', 'status', '--porcelain'])
    scaling.require_success(status)
    if status['stdout']:
        raise ValueError('Measurement requires a clean checkout')


def _cache(session):
    return None if session is None else {'hits': session.hits, 'misses': session.misses, 'size': session.size}


def compile_fresh(path):
    """Keep loader/checker/source locals out of the persistent worker frame."""
    from modules import compile_path
    from ir import lower
    from frontend import Fault
    program, checker, diagnostics, sources = compile_path(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return lower(checker)


def run_worker(config):
    """Private strict-bootstrap worker; never call through ordinary imports."""
    import semantic_session
    if not semantic_session._BOOTSTRAPPED:
        raise RuntimeError('Worker requires the strict semantic source bootstrap')
    if config['mode'] not in ('verify', 'measure') or config['arm'] not in ARMS:
        raise ValueError('Unsupported worker mode/arm')
    runtime = semantic_session._RUNTIME
    runtime.validate()
    compiler = json.loads(json.dumps(asdict(runtime.identity)))
    work = Path(config['work_dir']).resolve()
    if (work / 'bench').exists():
        shutil.rmtree(work / 'bench')
    workload = scaling.generate_workload(work, config['workload']['name'],
        lines=config['workload']['requested_lines'], modules=config['workload']['modules'])
    session = semantic_session.SemanticSession(max_entries=1) if config['arm'] == 'session' else None
    result = {'phase': 'incomplete', 'arm': config['arm'], 'work_dir': str(work),
              'workload': {'name': workload.name, 'requested_lines': workload.requested_lines,
                           'actual_lines': workload.lines, 'modules': workload.modules},
              'compiler': compiler, 'max_entries': 1 if session else None, 'samples': []}
    for scenario in SCENARIOS:
        scaling.mutate(work, scenario)
        sources = scaling.inventory(work / 'bench')
        if config.get('reference'):
            expected = config['reference']['samples'][len(result['samples'])]
            if expected['scenario'] != scenario or expected['sources'] != sources:
                raise ValueError('Generated source/reference drift before compilation')
        runtime.validate()
        before = _cache(session)
        started = time.perf_counter_ns() if config['mode'] == 'measure' else None
        if session:
            ir = session.compile(workload.source)
        else:
            ir = compile_fresh(workload.source)
        duration = time.perf_counter_ns() - started if started is not None else None
        # All guards and canonical verification below are outside the timer.
        # Session's own discovery/identity guards remain inside its compile call.
        runtime.validate()
        if scaling.inventory(work / 'bench') != sources:
            raise ValueError('Source changed during compilation')
        fingerprint = canonical_ir_sha256(ir)
        del ir
        runtime.validate()
        if scaling.inventory(work / 'bench') != sources:
            raise ValueError('Source changed during canonical verification')
        sample = {'scenario': scenario, 'duration_ns': duration, 'cache_before': before,
                  'cache_after': _cache(session), 'sources': sources, 'ir_sha256': fingerprint}
        result['samples'].append(sample)
        if config.get('reference') and fingerprint != expected['ir_sha256']:
            raise ValueError('Complete IR differs from fresh checked reference')
    runtime.validate()
    result['phase'] = 'measured' if config['mode'] == 'measure' else 'verified'
    result['peak_rss'] = {'value': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                          'unit': 'KiB' if sys.platform.startswith('linux') else 'platform-dependent',
                          'scope': RSS_SCOPE}
    validate_worker(result, config.get('reference'))
    if session:
        session.close()
    return result


def validate_worker(record, reference=None):
    try:
        _validate_worker(record, reference)
    except (KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError('Malformed worker receipt') from error


def _validate_worker(record, reference=None):
    if record.get('phase') not in ('verified', 'measured') or record.get('arm') not in ARMS:
        raise ValueError('Incomplete/unsupported worker receipt')
    samples = record.get('samples', [])
    if [row.get('scenario') for row in samples] != list(SCENARIOS):
        raise ValueError('Missing, duplicate or reordered scenario')
    if (record['peak_rss']['unit'] != 'KiB' or type(record['peak_rss']['value']) is not int
            or record['peak_rss']['value'] < 0):
        raise ValueError('Benchmark requires Linux KiB process peak RSS')
    if record['peak_rss']['scope'] != RSS_SCOPE:
        raise ValueError('Ambiguous process peak RSS scope')
    before = {'hits': 0, 'misses': 0, 'size': 0}
    for index, row in enumerate(samples):
        duration = row.get('duration_ns')
        if record['phase'] == 'measured':
            if type(duration) is not int or duration <= 0:
                raise ValueError('Missing positive compile duration')
        elif duration is not None:
            raise ValueError('Verification contains compile timing')
        if not row.get('sources') or len(row.get('ir_sha256', '')) != 64:
            raise ValueError('Missing source/complete IR evidence')
        if record['arm'] == 'session':
            after = {'hits': 1 if index >= 1 else 0,
                     'misses': 1 if index < 2 else index, 'size': 1}
            if record.get('max_entries') != 1 or row['cache_before'] != before or row['cache_after'] != after:
                raise ValueError('Unexpected semantic hit/miss/retention')
            before = after
        elif row['cache_before'] is not None or row['cache_after'] is not None:
            raise ValueError('Fresh arm claims semantic reuse')
    if samples[0]['sources'] != samples[1]['sources']:
        raise ValueError('Unchanged scenario changed sources')
    if samples[1]['sources'] == samples[2]['sources'] or samples[2]['sources'] == samples[3]['sources']:
        raise ValueError('Edit scenario did not change sources')
    if reference:
        validate_worker(reference)
        if record['work_dir'] != reference['work_dir'] or record['workload'] != reference['workload'] or record['compiler'] != reference['compiler']:
            raise ValueError('Reference path/workload/compiler identity drift')
        for row, expected in zip(samples, reference['samples']):
            if row['sources'] != expected['sources'] or row['ir_sha256'] != expected['ir_sha256']:
                raise ValueError('Source or complete IR differs from reference')


def summarize(report):
    if report.get('phase') != 'measure' or len(report.get('rounds', [])) < 3:
        raise ValueError('At least three complete paired rounds are required')
    rounds = report['rounds']
    if [r['round'] for r in rounds] != list(range(len(rounds))):
        raise ValueError('Missing/duplicate paired rounds')
    sizes = list(rounds[0]['workloads'])
    compile_rows, paired, rebuild = [], [], []
    for r in rounds:
        if set(r['workloads']) != set(sizes):
            raise ValueError('Missing paired workload')
        for size in sizes:
            if set(r['workloads'][size]) != set(ARMS):
                raise ValueError('Missing paired arm')
            for arm in ARMS:
                validate_worker(r['workloads'][size][arm], report['verification']['workloads'][size])
    for size in sizes:
        for index, scenario in enumerate(SCENARIOS):
            observations = {arm: [r['workloads'][size][arm]['samples'][index]['duration_ns'] for r in rounds] for arm in ARMS}
            for arm in ARMS:
                compile_rows.append({'size': size, 'scenario': scenario, 'arm': arm, 'ns': stats(observations[arm])})
            paired.append({'size': size, 'scenario': scenario, 'pairs': len(rounds),
                           'session_over_fresh': stats([a / b for a, b in zip(observations['session'], observations['fresh'])])})
        for index, scenario in enumerate(SCENARIOS[1:], 1):
            rebuild.append({'size': size, 'scenario': scenario, 'pairs': len(rounds),
                            'rebuild_over_cold': stats([r['workloads'][size]['session']['samples'][index]['duration_ns'] /
                                r['workloads'][size]['session']['samples'][0]['duration_ns'] for r in rounds])})
    return {'compile': compile_rows, 'paired': paired, 'session_rebuild': rebuild}


def render(report):
    summary = summarize(report)
    def display(s, divisor=1):
        return f'{s["median"]/divisor:.3f} [{s["min"]/divisor:.3f}–{s["max"]/divisor:.3f}]'
    lines = ['# Persistent semantic session comparison', '',
        'Same compiler revision; fixed cold → unchanged → leaf-body → public-interface order.',
        'Compile-operation wall time includes discovery/checking/lowering and session guards/copies as applicable. It excludes bootstrap, harness guards, canonical verification, emission and execution. This is not end-to-end CLI time.',
        'Session max_entries=1; cold/mutated requests miss, only unchanged requests hit. Fresh arm has no ParseCache or semantic cache.', '',
        '| Size | Scenario | Arm | Seconds median [min–max] |', '| --- | --- | --- | ---: |']
    for row in summary['compile']:
        lines.append(f'| {row["size"]} | {row["scenario"]} | {row["arm"]} | {display(row["ns"],1e9)} |')
    lines += ['', '| Size | Scenario | Paired session / fresh ratio [min–max] |', '| --- | --- | ---: |']
    for row in summary['paired']:
        lines.append(f'| {row["size"]} | {row["scenario"]} | {display(row["session_over_fresh"])} |')
    lines += ['', '| Size | Session scenario | Paired rebuild / session cold ratio [min–max] |', '| --- | --- | ---: |']
    for row in summary['session_rebuild']:
        lines.append(f'| {row["size"]} | {row["scenario"]} | {display(row["rebuild_over_cold"])} |')
    lines += ['', '| Round | Size | Arm | Whole-worker peak RSS KiB |', '| ---: | --- | --- | ---: |']
    for r in report['rounds']:
        for size, workers in r['workloads'].items():
            for arm in ARMS:
                lines.append(f'| {r["round"]} | {size} | {arm} | {workers[arm]["peak_rss"]["value"]} |')
    lines += ['', RSS_SCOPE, '',
        'Reference and measured complete IR graph fingerprints agree, including metadata and alias edges. This checks equivalence to a fresh compile, not independent numeric execution correctness.',
        'Three or more paired rounds; observed ranges are not confidence intervals. Fixed dependency-ordered scenarios and unmanaged OS caches prevent causal attribution to one compiler phase. Separate processes per size/round/arm; arm order alternates by round.',
        'Synthetic arithmetic scalability workload; no real-application or universal speedup claim. Source/compiler/tool pins and exact order are retained in raw.json.', '']
    return '\n'.join(lines)


def _launch(destination, config, label):
    request = destination / (label + '.request.json')
    response = destination / (label + '.json')
    if request.exists() or response.exists():
        raise ValueError('Worker evidence already exists')
    scaling.write_json(request, config)
    command = [sys.executable, '-I', '-S', str(ROOT / 'semantic_session.py'), str(Path(__file__).resolve()), '_worker', str(request), str(response)]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f'Worker failed ({label}): {result.stderr}')
    receipt = json.loads(response.read_text())
    validate_worker(receipt, config.get('reference'))
    return receipt


def prepare(dest, sizes=tuple(SIZES), lines=None, modules=None):
    dest = Path(dest).resolve()
    if dest.exists() and any(dest.iterdir()):
        raise ValueError('Verification output must be empty')
    dest.mkdir(parents=True, exist_ok=True)
    before = pins()
    result = {'format': FORMAT, 'phase': 'incomplete', 'pins': before, 'workloads': {}, 'session_checks': {},
              'scenario_order': list(SCENARIOS), 'session_max_entries': 1}
    scaling.write_json(dest / 'verification.json', result)
    for size in sizes:
        if size not in SIZES:
            raise ValueError('Unsupported size')
        requested = SIZES[size] if lines is None else lines
        config = {'mode': 'verify', 'arm': 'fresh', 'work_dir': str(dest / size / 'work'),
                  'workload': {'name': size, 'requested_lines': requested,
                               'modules': max(2, requested // 250) if modules is None else modules}}
        result['workloads'][size] = _launch(dest, config, 'verify-' + size)
        session_config = {**config, 'arm': 'session', 'reference': result['workloads'][size]}
        result['session_checks'][size] = _launch(dest, session_config, 'verify-session-' + size)
        print(f'Verified {size}: fresh reference and session hit/edit behavior', flush=True)
    if pins() != before:
        raise ValueError('Source/compiler/tool drift during verification')
    result['phase'] = 'verify'
    scaling.write_json(dest / 'verification.json', result)
    return result


def measure(dest, rounds=3):
    if type(rounds) is not int or rounds < 3:
        raise ValueError('At least three paired rounds required')
    dest = Path(dest).resolve()
    verification_path = dest / 'verification.json'
    verification_bytes = verification_path.read_bytes()
    verification = json.loads(verification_bytes)
    if verification['phase'] != 'verify' or verification['pins'] != pins():
        raise ValueError('Source/compiler/tool drift before measurement')
    _require_clean_checkout()
    references = verification.get('workloads')
    session_checks = verification.get('session_checks')
    if (not isinstance(references, dict) or not references or not isinstance(session_checks, dict)
            or set(session_checks) != set(references)):
        raise ValueError('Missing verified session hit/edit evidence')
    for size, reference in references.items():
        session_check = session_checks[size]
        validate_worker(reference)
        validate_worker(session_check, reference)
        if (reference['phase'] != 'verified' or reference['arm'] != 'fresh'
                or session_check['phase'] != 'verified' or session_check['arm'] != 'session'):
            raise ValueError('Invalid verified reference/session evidence')
    raw_path = dest / 'raw.json'
    if raw_path.exists() or (dest / 'report.md').exists():
        raise ValueError('Measurement evidence already exists')
    result = {'format': FORMAT, 'phase': 'incomplete', 'verification': verification,
              'verification_sha256': scaling.sha256(verification_bytes), 'rounds': []}
    scaling.write_json(raw_path, result)
    try:
        for index in range(rounds):
            row = {'round': index, 'arm_order': list(ARMS if index % 2 == 0 else reversed(ARMS)), 'workloads': {}}
            result['rounds'].append(row)
            for size, reference in verification['workloads'].items():
                workers = row['workloads'][size] = {}
                for arm in row['arm_order']:
                    config = {'mode': 'measure', 'arm': arm, 'work_dir': reference['work_dir'],
                              'workload': {k: reference['workload'][k] for k in ('name', 'requested_lines', 'modules')},
                              'reference': reference}
                    workers[arm] = _launch(dest, config, f'measure-{index}-{size}-{arm}')
                    scaling.write_json(raw_path, result)
                    print(f'Measured round {index + 1}/{rounds} {size} {arm}', flush=True)
        _require_clean_checkout()
        if verification_path.read_bytes() != verification_bytes or verification['pins'] != pins():
            raise ValueError('Source/compiler/tool/verification drift after measurement')
        result['phase'] = 'measure'
        result['summaries'] = summarize(result)
    except BaseException as error:
        result['error'] = {'type': type(error).__name__, 'message': str(error)}
        raise
    finally:
        scaling.write_json(raw_path, result)
    (dest / 'report.md').write_text(render(result))
    return result


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == '_worker':
        request, response = map(Path, args[1:])
        try:
            record = run_worker(json.loads(request.read_text()))
        except BaseException as error:
            scaling.write_json(response, {'phase': 'failed', 'error': {'type': type(error).__name__, 'message': str(error)}})
            raise
        scaling.write_json(response, record)
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('verify', 'measure'))
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--sizes', nargs='+', choices=tuple(SIZES), default=list(SIZES))
    parser.add_argument('--lines', type=int)
    parser.add_argument('--modules', type=int)
    parser.add_argument('--rounds', type=int, default=3)
    options = parser.parse_args(args)
    if options.phase == 'verify':
        prepare(options.output_dir, options.sizes, options.lines, options.modules)
    else:
        measure(options.output_dir, options.rounds)


if __name__ == '__main__':
    main()

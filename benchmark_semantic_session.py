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
FUNCTION_REUSE_ARMS = ('function-reuse', 'fresh-stable')
SCENARIOS = scaling.EDIT_SCENARIOS
FORMAT = 'unified.semantic-session-benchmark.v1'
RSS_SCOPE = ('Whole worker process cumulative high-water RSS, including bootstrap, '
             'all compile scenarios, retained snapshot/returned IR and post-call '
             'canonical verification; not isolated per-call or cache-only memory.')
QUICK_SCENARIOS = ('cold', 'unchanged', 'leaf-body')
QUICK_DEADLINE_SECONDS = 300
QUICK_RSS_SCOPE = ('Whole worker process cumulative high-water RSS; measured workers '
                   'exclude canonical IR hashing (preflight fingerprints only).')


def stats(values):
    if not values:
        raise ValueError('No observations')
    return {'median': statistics.median(values), 'min': min(values), 'max': max(values)}


def canonical_ir_sha256(ir):
    """Stream complete supported IR graphs, preserving aliases without repr.

    Object numbers follow deterministic insertion-order traversal. Active backedges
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
            for k in value:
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


def compile_fresh_stable(path):
    """Fresh identity-aware lowering for the function-reuse comparison arm."""
    from modules import ModuleLoader
    from ir import lower
    from frontend import Fault
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return lower(checker, stable_bindings=True)


def run_worker(config):
    """Private strict-bootstrap worker; never call through ordinary imports."""
    import semantic_session
    if not semantic_session._BOOTSTRAPPED:
        raise RuntimeError('Worker requires the strict semantic source bootstrap')
    accepted_arms = ARMS + FUNCTION_REUSE_ARMS if config.get('benchmark_kind') == 'function-reuse' else ARMS
    if config['mode'] not in ('verify', 'measure') or config['arm'] not in accepted_arms:
        raise ValueError('Unsupported worker mode/arm')
    scenarios = tuple(config.get('scenarios', SCENARIOS))
    if not scenarios or any(item not in SCENARIOS for item in scenarios):
        raise ValueError('Unsupported worker scenarios')
    runtime = semantic_session._RUNTIME
    runtime.validate()
    compiler = json.loads(json.dumps(asdict(runtime.identity)))
    work = Path(config['work_dir']).resolve()
    if (work / 'bench').exists():
        shutil.rmtree(work / 'bench')
    workload = scaling.generate_workload(work, config['workload']['name'],
        lines=config['workload']['requested_lines'], modules=config['workload']['modules'])
    session = semantic_session.SemanticSession(max_entries=1) if config['arm'] == 'session' else None
    reuse_session = None
    if config['arm'] == 'function-reuse':
        from incremental_functions import FunctionReuseSession
        reuse_session = FunctionReuseSession()
    result = {'phase': 'incomplete', 'arm': config['arm'], 'work_dir': str(work),
              'workload': {'name': workload.name, 'requested_lines': workload.requested_lines,
                           'actual_lines': workload.lines, 'modules': workload.modules},
              'compiler': compiler, 'max_entries': 1 if session else None, 'samples': [],
              'scenario_order': list(scenarios),
              'benchmark_kind': config.get('benchmark_kind', 'semantic-session')}
    for scenario in scenarios:
        scaling.mutate(work, scenario)
        sources = scaling.inventory(work / 'bench')
        if config.get('reference'):
            expected = config['reference']['samples'][len(result['samples'])]
            if expected['scenario'] != scenario or expected['sources'] != sources:
                raise ValueError('Generated source/reference drift before compilation')
        runtime.validate()
        before = _cache(session)
        started = time.perf_counter_ns() if config['mode'] == 'measure' else None
        reuse_result = None
        if reuse_session:
            reuse_result = reuse_session.compile(workload.source)
            ir = reuse_result.ir
        elif session:
            ir = session.compile(workload.source)
        elif config['arm'] == 'fresh-stable':
            ir = compile_fresh_stable(workload.source)
        else:
            ir = compile_fresh(workload.source)
        duration = time.perf_counter_ns() - started if started is not None else None
        # All guards and canonical verification below are outside the timer.
        # Session's own discovery/identity guards remain inside its compile call.
        runtime.validate()
        if scaling.inventory(work / 'bench') != sources:
            raise ValueError('Source changed during compilation')
        fingerprint = canonical_ir_sha256(ir) if config.get('fingerprint_ir', True) else None
        del ir
        runtime.validate()
        if scaling.inventory(work / 'bench') != sources:
            raise ValueError('Source changed during postcompile verification')
        sample = {'scenario': scenario, 'duration_ns': duration, 'cache_before': before,
                  'cache_after': _cache(session), 'sources': sources}
        if reuse_result is not None:
            sample['reuse_counters'] = {
                'eligible_functions': reuse_result.eligible_functions,
                'body_hits': reuse_result.lowered_body_hits,
                'snapshot_hits': reuse_result.snapshot_hits,
                'snapshots_built': reuse_result.snapshots_built,
                'body_checks': reuse_result.body_checks,
                'body_skips': reuse_result.body_skips,
                'ownership_checks': reuse_result.ownership_checks,
                'ownership_skips': reuse_result.ownership_skips,
            }
        if fingerprint is not None:
            sample['ir_sha256'] = fingerprint
        result['samples'].append(sample)
        if config.get('reference') and config.get('fingerprint_ir', True) and fingerprint != expected['ir_sha256']:
            raise ValueError('Complete IR differs from fresh checked reference')
    runtime.validate()
    result['phase'] = 'measured' if config['mode'] == 'measure' else 'verified'
    result['peak_rss'] = {'value': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                          'unit': 'KiB' if sys.platform.startswith('linux') else 'platform-dependent',
                          'scope': RSS_SCOPE if config.get('fingerprint_ir', True) else QUICK_RSS_SCOPE}
    result['verification_scope'] = config.get('verification_scope', 'full')
    validate_worker(result, config.get('reference'))
    if session:
        session.close()
    if reuse_session:
        reuse_session.close()
    return result


def validate_worker(record, reference=None):
    try:
        _validate_worker(record, reference)
    except (KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError('Malformed worker receipt') from error


def _validate_worker(record, reference=None):
    arms = FUNCTION_REUSE_ARMS if record.get('benchmark_kind') == 'function-reuse' else ARMS
    if record.get('phase') not in ('verified', 'measured') or record.get('arm') not in arms:
        raise ValueError('Incomplete/unsupported worker receipt')
    samples = record.get('samples', [])
    scenarios = tuple(record.get('scenario_order', [row.get('scenario') for row in samples]))
    if not scenarios or [row.get('scenario') for row in samples] != list(scenarios):
        raise ValueError('Missing, duplicate or reordered scenario')
    if (record['peak_rss']['unit'] != 'KiB' or type(record['peak_rss']['value']) is not int
            or record['peak_rss']['value'] < 0):
        raise ValueError('Benchmark requires Linux KiB process peak RSS')
    verification_scope = record.get('verification_scope', 'full')
    expected_rss_scope = QUICK_RSS_SCOPE if verification_scope == 'preflight-only' and record['phase'] == 'measured' else RSS_SCOPE
    if record['peak_rss']['scope'] != expected_rss_scope:
        raise ValueError('Ambiguous process peak RSS scope')
    before = {'hits': 0, 'misses': 0, 'size': 0}
    for index, row in enumerate(samples):
        duration = row.get('duration_ns')
        if record['phase'] == 'measured':
            if type(duration) is not int or duration <= 0:
                raise ValueError('Missing positive compile duration')
        elif duration is not None:
            raise ValueError('Verification contains compile timing')
        if not row.get('sources'):
            raise ValueError('Missing source evidence')
        if verification_scope == 'preflight-only' and record['phase'] == 'measured':
            if 'ir_sha256' in row:
                raise ValueError('Timed worker must not fingerprint IR')
        elif len(row.get('ir_sha256', '')) != 64:
            raise ValueError('Missing complete IR evidence')
        if record['arm'] == 'session':
            after = {'hits': 1 if index >= 1 else 0,
                     'misses': 1 if index < 2 else index, 'size': 1}
            if record.get('max_entries') != 1 or row['cache_before'] != before or row['cache_after'] != after:
                raise ValueError('Unexpected semantic hit/miss/retention')
            before = after
        elif record['arm'] == 'function-reuse':
            counters = row.get('reuse_counters')
            fields = ('eligible_functions', 'body_hits', 'snapshot_hits', 'snapshots_built',
                      'body_checks', 'body_skips', 'ownership_checks', 'ownership_skips')
            if (not isinstance(counters, dict)
                    or any(type(counters.get(name)) is not int or counters[name] < 0 for name in fields)
                    or counters['body_hits'] > counters['eligible_functions']
                    or counters['snapshot_hits'] > counters['eligible_functions']):
                raise ValueError('Missing or inconsistent function-reuse counters')
            if row['cache_before'] is not None or row['cache_after'] is not None:
                raise ValueError('Function reuse claims semantic-session cache counters')
        elif row['cache_before'] is not None or row['cache_after'] is not None:
            raise ValueError('Fresh arm claims semantic reuse')
    if samples[0]['sources'] != samples[1]['sources']:
        raise ValueError('Unchanged scenario changed sources')
    if samples[1]['sources'] == samples[2]['sources']:
        raise ValueError('Edit scenario did not change sources')
    if len(samples) > 3 and samples[2]['sources'] == samples[3]['sources']:
        raise ValueError('Edit scenario did not change sources')
    if reference:
        validate_worker(reference)
        if record['work_dir'] != reference['work_dir'] or record['workload'] != reference['workload'] or record['compiler'] != reference['compiler']:
            raise ValueError('Reference path/workload/compiler identity drift')
        for row, expected in zip(samples, reference['samples']):
            if row['sources'] != expected['sources']:
                raise ValueError('Source differs from reference')
            if verification_scope != 'preflight-only' and row['ir_sha256'] != expected['ir_sha256']:
                raise ValueError('Source or complete IR differs from reference')


def summarize(report):
    if report.get('phase') not in ('measure', 'quick') or len(report.get('rounds', [])) < 3:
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
        scenarios = report.get('scenario_order', SCENARIOS)
        for index, scenario in enumerate(scenarios):
            observations = {arm: [r['workloads'][size][arm]['samples'][index]['duration_ns'] for r in rounds] for arm in ARMS}
            for arm in ARMS:
                compile_rows.append({'size': size, 'scenario': scenario, 'arm': arm, 'ns': stats(observations[arm])})
            paired.append({'size': size, 'scenario': scenario, 'pairs': len(rounds),
                           'session_over_fresh': stats([a / b for a, b in zip(observations['session'], observations['fresh'])])})
        for index, scenario in enumerate(scenarios[1:], 1):
            rebuild.append({'size': size, 'scenario': scenario, 'pairs': len(rounds),
                            'rebuild_over_cold': stats([r['workloads'][size]['session']['samples'][index]['duration_ns'] /
                                r['workloads'][size]['session']['samples'][0]['duration_ns'] for r in rounds])})
    return {'compile': compile_rows, 'paired': paired, 'session_rebuild': rebuild}


def render(report):
    summary = summarize(report)
    scenarios = report.get('scenario_order', SCENARIOS)
    def display(s, divisor=1):
        return f'{s["median"]/divisor:.3f} [{s["min"]/divisor:.3f}–{s["max"]/divisor:.3f}]'
    lines = ['# Persistent semantic session comparison', '',
        'Same compiler revision; fixed ' + ' → '.join(scenarios) + ' order.',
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
    lines += ['', QUICK_RSS_SCOPE if report.get('mode') == 'quick' else RSS_SCOPE, '',
        ('Complete IR graph fingerprints agree during preflight; timed workers do not fingerprint.' if report.get('mode') == 'quick' else 'Reference and measured complete IR graph fingerprints agree, including metadata and alias edges. This checks equivalence to a fresh compile, not independent numeric execution correctness.'),
        'Three or more paired rounds; observed ranges are not confidence intervals. Fixed dependency-ordered scenarios and unmanaged OS caches prevent causal attribution to one compiler phase. Separate processes per size/round/arm; arm order alternates by round.',
        'Synthetic arithmetic scalability workload; no real-application or universal speedup claim. Source/compiler/tool pins and exact order are retained in raw.json.', '']
    return '\n'.join(lines)


class QuickDeadlineExceeded(TimeoutError):
    pass


def _worker_response_text(path):
    try:
        return path.read_text()
    except OSError:
        return None


def _launch(destination, config, label, *, deadline=None, clock=time.monotonic):
    request = destination / (label + '.request.json')
    response = destination / (label + '.json')
    if request.exists() or response.exists():
        raise ValueError('Worker evidence already exists')
    scaling.write_json(request, config)
    command = [sys.executable, '-I', '-S', str(ROOT / 'semantic_session.py'), str(Path(__file__).resolve()), '_worker', str(request), str(response)]
    if deadline is None:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    else:
        remaining = deadline - clock()
        if remaining <= 0:
            scaling.write_json(response, {'phase': 'incomplete', 'error': {'type': 'QuickDeadlineExceeded', 'message': 'Shared quick deadline expired before worker start'}})
            raise QuickDeadlineExceeded('Shared quick deadline expired before worker start')
        child = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        remaining = deadline - clock()
        if remaining <= 0:
            child.kill()
            stdout, stderr = child.communicate()
            scaling.write_json(response, {'phase': 'incomplete', 'error': {'type': 'QuickDeadlineExceeded', 'message': 'Worker killed at shared quick deadline during process start'}, 'stdout': stdout, 'stderr': stderr, 'returncode': child.returncode, 'worker_response': _worker_response_text(response)})
            raise QuickDeadlineExceeded('Shared quick deadline expired during worker start')
        try:
            stdout, stderr = child.communicate(timeout=remaining)
            result = subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
        except subprocess.TimeoutExpired:
            child.kill()
            stdout, stderr = child.communicate()
            scaling.write_json(response, {'phase': 'incomplete', 'error': {'type': 'QuickDeadlineExceeded', 'message': 'Worker killed at shared quick deadline'}, 'stdout': stdout, 'stderr': stderr, 'returncode': child.returncode, 'worker_response': _worker_response_text(response)})
            raise QuickDeadlineExceeded('Shared quick deadline expired during worker')
        if clock() >= deadline:
            scaling.write_json(response, {'phase': 'incomplete', 'error': {'type': 'QuickDeadlineExceeded', 'message': 'Worker completed at or after shared quick deadline'}, 'stdout': result.stdout, 'stderr': result.stderr, 'returncode': result.returncode, 'worker_response': _worker_response_text(response)})
            raise QuickDeadlineExceeded('Shared quick deadline expired at worker completion')
    if result.returncode:
        if deadline is not None:
            scaling.write_json(destination / (label + '.logs.json'),
                               {'command': command, 'returncode': result.returncode,
                                'stdout': result.stdout, 'stderr': result.stderr,
                                'worker_response': _worker_response_text(response)})
        raise ValueError(f'Worker failed ({label}): {result.stderr}')
    receipt = json.loads(response.read_text())
    expected_scope = config.get('verification_scope', 'full')
    if receipt.get('verification_scope', 'full') != expected_scope:
        raise ValueError(f'Worker scope mismatch ({label})')
    if config.get('fingerprint_ir', True) is False and any('ir_sha256' in row for row in receipt.get('samples', [])):
        raise ValueError(f'Timed worker emitted forbidden IR fingerprints ({label})')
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


def _quick_verification_valid(verification, dest, current_pins):
    if (verification.get('format') != FORMAT or verification.get('phase') != 'verify'
            or verification.get('pins') != current_pins
            or verification.get('scenario_order') != list(QUICK_SCENARIOS)
            or verification.get('quick') is not True):
        return False
    references, checks = verification.get('workloads'), verification.get('session_checks')
    if not isinstance(references, dict) or set(references) != {'medium'} or not isinstance(checks, dict) or set(checks) != {'medium'}:
        return False
    reference = references['medium']
    check = checks['medium']
    expected_work = str((dest / 'medium' / 'work').resolve())
    try:
        validate_worker(reference)
        validate_worker(check, reference)
    except ValueError:
        return False
    workload = reference.get('workload', {})
    modules = max(2, SIZES['medium'] // 250)
    rows = max(1, (SIZES['medium'] - 12 - modules * 8) // (modules * 3))
    expected_actual_lines = modules * (8 + 3 * rows) + (2 * modules + 7) + 2
    return (reference.get('phase') == 'verified' and reference.get('arm') == 'fresh'
            and check.get('phase') == 'verified' and check.get('arm') == 'session'
            and reference.get('scenario_order') == list(QUICK_SCENARIOS)
            and check.get('scenario_order') == list(QUICK_SCENARIOS)
            and reference.get('work_dir') == expected_work and check.get('work_dir') == expected_work
            and workload == {'name': 'medium', 'requested_lines': SIZES['medium'],
                             'actual_lines': expected_actual_lines, 'modules': modules})


def quick(dest, *, deadline_seconds=QUICK_DEADLINE_SECONDS, clock=time.monotonic):
    """Run fixed 50k, three-scenario paired comparison under one wall deadline."""
    if (type(deadline_seconds) not in (int, float) or not math.isfinite(deadline_seconds)
            or deadline_seconds <= 0 or deadline_seconds > QUICK_DEADLINE_SECONDS):
        raise ValueError('Quick deadline must be finite, positive and at most 300 seconds')
    dest = Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    raw_path, verification_path = dest / 'raw.json', dest / 'verification.json'
    if raw_path.exists() or (dest / 'report.md').exists():
        raise ValueError('Quick evidence already exists')
    started = clock()
    deadline = started + deadline_seconds
    before = pins()
    raw = {'format': FORMAT, 'phase': 'incomplete', 'mode': 'quick', 'deadline_seconds': deadline_seconds,
           'verification_scope': 'preflight-only', 'scenario_order': list(QUICK_SCENARIOS),
           'rss_scope': QUICK_RSS_SCOPE, 'rounds': []}
    scaling.write_json(raw_path, raw)
    verification_bytes = None
    try:
        _require_clean_checkout()
        if verification_path.exists():
            verification_bytes = verification_path.read_bytes()
            verification = json.loads(verification_bytes)
            if not _quick_verification_valid(verification, dest, before):
                raise ValueError('Existing preflight does not exactly match quick pins, 50k workload, scenarios and paths')
        else:
            verification = {'format': FORMAT, 'phase': 'incomplete', 'quick': True, 'pins': before,
                            'workloads': {}, 'session_checks': {}, 'scenario_order': list(QUICK_SCENARIOS),
                            'session_max_entries': 1}
            scaling.write_json(verification_path, verification)
            config = {'mode': 'verify', 'arm': 'fresh', 'work_dir': str(dest / 'medium' / 'work'),
                      'workload': {'name': 'medium', 'requested_lines': SIZES['medium'],
                                   'modules': max(2, SIZES['medium'] // 250)},
                      'scenarios': list(QUICK_SCENARIOS), 'fingerprint_ir': True}
            verification['workloads']['medium'] = _launch(dest, config, 'quick-verify-fresh', deadline=deadline, clock=clock)
            scaling.write_json(verification_path, verification)
            session_config = {**config, 'arm': 'session', 'reference': verification['workloads']['medium']}
            verification['session_checks']['medium'] = _launch(dest, session_config, 'quick-verify-session', deadline=deadline, clock=clock)
            if pins() != before:
                raise ValueError('Source/compiler/tool drift during quick preflight')
            verification['phase'] = 'verify'
            verification_bytes = json.dumps(verification, sort_keys=True, indent=2).encode('utf-8') + b'\n'
            verification_path.write_bytes(verification_bytes)
        if not verification_bytes:
            verification_bytes = verification_path.read_bytes()
        raw['verification'] = verification
        raw['verification_sha256'] = scaling.sha256(verification_bytes)
        scaling.write_json(raw_path, raw)
        reference = verification['workloads']['medium']
        for index in range(3):
            row = {'round': index, 'arm_order': list(ARMS if index % 2 == 0 else reversed(ARMS)), 'workloads': {'medium': {}}}
            raw['rounds'].append(row)
            for arm in row['arm_order']:
                config = {'mode': 'measure', 'arm': arm, 'work_dir': reference['work_dir'],
                          'workload': {k: reference['workload'][k] for k in ('name', 'requested_lines', 'modules')},
                          'reference': reference, 'scenarios': list(QUICK_SCENARIOS),
                          'fingerprint_ir': False, 'verification_scope': 'preflight-only'}
                row['workloads']['medium'][arm] = _launch(dest, config, f'quick-{index}-medium-{arm}', deadline=deadline, clock=clock)
                scaling.write_json(raw_path, raw)
            if clock() >= deadline:
                raise QuickDeadlineExceeded('Shared quick deadline expired between workers')
        _require_clean_checkout()
        if clock() >= deadline:
            raise QuickDeadlineExceeded('Shared quick deadline expired at completion')
        if verification_path.read_bytes() != verification_bytes or pins() != before:
            raise ValueError('Source/compiler/tool/verification drift after quick measurement')
        raw['phase'] = 'quick'
        raw['summaries'] = summarize(raw)
        scaling.write_json(raw_path, raw)
        (dest / 'report.md').write_text(render(raw))
        return raw
    except BaseException as error:
        raw['phase'] = 'incomplete'
        raw['error'] = {'type': type(error).__name__, 'message': str(error)}
        scaling.write_json(raw_path, raw)
        raise


def _function_reuse_summary(report):
    if report.get('phase') != 'quick-function-reuse' or len(report.get('rounds', ())) != 3:
        raise ValueError('Function-reuse summary requires three complete paired rounds')
    observations = {arm: {scenario: [] for scenario in QUICK_SCENARIOS}
                    for arm in FUNCTION_REUSE_ARMS}
    counters = {scenario: [] for scenario in QUICK_SCENARIOS}
    for row in report['rounds']:
        if set(row.get('workloads', {}).get('medium', {})) != set(FUNCTION_REUSE_ARMS):
            raise ValueError('Incomplete function-reuse paired round')
        for arm in FUNCTION_REUSE_ARMS:
            record = row['workloads']['medium'][arm]
            validate_worker(record, report['verification']['workloads']['medium'])
            for index, scenario in enumerate(QUICK_SCENARIOS):
                observations[arm][scenario].append(record['samples'][index]['duration_ns'])
                if arm == 'function-reuse':
                    counters[scenario].append(record['samples'][index]['reuse_counters'])
    compile_rows, paired, reuse_counts = [], [], []
    for scenario in QUICK_SCENARIOS:
        for arm in FUNCTION_REUSE_ARMS:
            compile_rows.append({'scenario': scenario, 'arm': arm,
                                 'ns': stats(observations[arm][scenario])})
        paired.append({'scenario': scenario, 'pairs': 3,
                       'function_reuse_over_fresh_stable': stats([
                           a / b for a, b in zip(observations['function-reuse'][scenario],
                                                 observations['fresh-stable'][scenario])])})
        if any(item != counters[scenario][0] for item in counters[scenario][1:]):
            raise ValueError('Function-reuse work counters vary across paired rounds')
        reuse_counts.append({'scenario': scenario, **counters[scenario][0]})
    return {'compile': compile_rows, 'paired': paired, 'reuse_counters': reuse_counts}


def _render_function_reuse(report):
    summary = _function_reuse_summary(report)
    lines = [
        '# Function reuse comparison', '',
        'Fixed 50k benchmark_scalability workload; cold, unchanged, then leaf-body edit.',
        'Function-reuse uses stable source identities and stable binding IDs. Fresh-stable runs the same identity-aware lowering without cache reuse. Timings cover compile calls only; full IR verification occurred in preflight, and timed workers do not fingerprint.',
        '', '| Scenario | Arm | Seconds median [min–max] |', '| --- | --- | ---: |']
    for row in summary['compile']:
        s = row['ns']
        lines.append(f'| {row["scenario"]} | {row["arm"]} | {s["median"]/1e9:.3f} [{s["min"]/1e9:.3f}–{s["max"]/1e9:.3f}] |')
    lines += ['', '| Scenario | Function reuse / fresh-stable ratio [min–max] |', '| --- | ---: |']
    for row in summary['paired']:
        s = row['function_reuse_over_fresh_stable']
        lines.append(f'| {row["scenario"]} | {s["median"]:.3f} [{s["min"]:.3f}–{s["max"]:.3f}] |')
    lines += ['', '| Scenario | Eligible cached functions | Lowered body hits | Snapshot hits | Snapshots built |',
              '| --- | ---: | ---: | ---: | ---: |']
    for row in summary['reuse_counters']:
        lines.append(f'| {row["scenario"]} | {row["eligible_functions"]} | {row["body_hits"]} | {row["snapshot_hits"]} | {row["snapshots_built"]} |')
    lines += ['', QUICK_RSS_SCOPE,
              'Complete canonical IR fingerprints were compared to fresh-stable preflight receipts. Deterministic reuse counters show eligible work skipped; timings are three paired rounds and are not confidence intervals.', '']
    return '\n'.join(lines)


def _valid_function_reuse_preflight(verification, dest, current_pins):
    if (verification.get('format') != FORMAT
            or verification.get('phase') != 'verify-function-reuse'
            or verification.get('pins') != current_pins
            or verification.get('scenario_order') != list(QUICK_SCENARIOS)
            or verification.get('benchmark_kind') != 'function-reuse'):
        return False
    references, checks = verification.get('workloads'), verification.get('function_reuse_checks')
    if not isinstance(references, dict) or set(references) != {'medium'}:
        return False
    if not isinstance(checks, dict) or set(checks) != {'medium'}:
        return False
    reference, check = references['medium'], checks['medium']
    expected_work = str((dest / 'medium' / 'work').resolve())
    try:
        validate_worker(reference)
        validate_worker(check, reference)
    except ValueError:
        return False
    workload = reference.get('workload', {})
    modules = max(2, SIZES['medium'] // 250)
    rows = max(1, (SIZES['medium'] - 12 - modules * 8) // (modules * 3))
    actual = modules * (8 + 3 * rows) + (2 * modules + 7) + 2
    samples = check.get('samples', ())
    cold = samples[0]['reuse_counters'] if len(samples) == 3 else {}
    unchanged = samples[1]['reuse_counters'] if len(samples) == 3 else {}
    edited = samples[2]['reuse_counters'] if len(samples) == 3 else {}
    useful = (len(samples) == 3 and cold['body_hits'] == 0
              and unchanged['body_hits'] > 0 and unchanged['snapshot_hits'] > 0
              and unchanged['body_skips'] > 0 and unchanged['ownership_skips'] > 0
              and unchanged['body_checks'] < cold['body_checks']
              and unchanged['ownership_checks'] < cold['ownership_checks']
              and edited['body_hits'] > 0 and edited['snapshot_hits'] > 0
              and edited['body_skips'] > 0 and edited['ownership_skips'] > 0
              and edited['body_checks'] < cold['body_checks']
              and edited['ownership_checks'] < cold['ownership_checks'])
    return (reference.get('arm') == 'fresh-stable' and check.get('arm') == 'function-reuse'
            and reference.get('work_dir') == expected_work and check.get('work_dir') == expected_work
            and reference.get('scenario_order') == list(QUICK_SCENARIOS)
            and check.get('scenario_order') == list(QUICK_SCENARIOS)
            and workload == {'name': 'medium', 'requested_lines': SIZES['medium'],
                             'actual_lines': actual, 'modules': modules}
            and useful)


def quick_function_reuse(dest, *, deadline_seconds=QUICK_DEADLINE_SECONDS, clock=time.monotonic):
    """Bounded 50k comparison for the distinct FunctionReuseSession producer."""
    if (type(deadline_seconds) not in (int, float) or not math.isfinite(deadline_seconds)
            or deadline_seconds <= 0 or deadline_seconds > QUICK_DEADLINE_SECONDS):
        raise ValueError('Quick deadline must be finite, positive and at most 300 seconds')
    dest = Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    verification_path = dest / 'function-reuse-verification.json'
    raw_path, report_path = dest / 'function-reuse-raw.json', dest / 'function-reuse-report.md'
    if raw_path.exists() or report_path.exists():
        raise ValueError('Function-reuse benchmark evidence already exists')
    deadline = clock() + deadline_seconds
    before = pins()
    raw = {'format': FORMAT, 'phase': 'incomplete', 'mode': 'quick-function-reuse',
           'benchmark_kind': 'function-reuse', 'deadline_seconds': deadline_seconds,
           'verification_scope': 'preflight-only', 'scenario_order': list(QUICK_SCENARIOS),
           'rss_scope': QUICK_RSS_SCOPE, 'rounds': []}
    scaling.write_json(raw_path, raw)
    verification_bytes = None
    try:
        _require_clean_checkout()
        if verification_path.exists():
            verification_bytes = verification_path.read_bytes()
            verification = json.loads(verification_bytes)
            if not _valid_function_reuse_preflight(verification, dest, before):
                raise ValueError('Existing function-reuse preflight does not match exact pins, workload, hits or paths')
        else:
            verification = {'format': FORMAT, 'phase': 'incomplete', 'benchmark_kind': 'function-reuse',
                            'pins': before, 'workloads': {}, 'function_reuse_checks': {},
                            'scenario_order': list(QUICK_SCENARIOS)}
            scaling.write_json(verification_path, verification)
            config = {'mode': 'verify', 'benchmark_kind': 'function-reuse',
                      'work_dir': str(dest / 'medium' / 'work'),
                      'workload': {'name': 'medium', 'requested_lines': SIZES['medium'],
                                   'modules': max(2, SIZES['medium'] // 250)},
                      'scenarios': list(QUICK_SCENARIOS), 'fingerprint_ir': True}
            verification['workloads']['medium'] = _launch(
                dest, {**config, 'arm': 'fresh-stable'}, 'function-reuse-verify-fresh',
                deadline=deadline, clock=clock)
            scaling.write_json(verification_path, verification)
            verification['function_reuse_checks']['medium'] = _launch(
                dest, {**config, 'arm': 'function-reuse',
                       'reference': verification['workloads']['medium']},
                'function-reuse-verify-cache', deadline=deadline, clock=clock)
            verification['phase'] = 'verify-function-reuse'
            if not _valid_function_reuse_preflight(verification, dest, before):
                raise ValueError('Function-reuse preflight did not demonstrate useful body and snapshot hits')
            if pins() != before:
                raise ValueError('Compiler/tool drift during function-reuse preflight')
            verification_bytes = json.dumps(verification, sort_keys=True, indent=2).encode('utf-8') + b'\n'
            verification_path.write_bytes(verification_bytes)
        if not verification_bytes:
            verification_bytes = verification_path.read_bytes()
        raw['verification'] = verification
        raw['verification_sha256'] = scaling.sha256(verification_bytes)
        scaling.write_json(raw_path, raw)
        reference = verification['workloads']['medium']
        for index in range(3):
            row = {'round': index,
                   'arm_order': list(FUNCTION_REUSE_ARMS if index % 2 == 0 else reversed(FUNCTION_REUSE_ARMS)),
                   'workloads': {'medium': {}}}
            raw['rounds'].append(row)
            for arm in row['arm_order']:
                config = {'mode': 'measure', 'benchmark_kind': 'function-reuse', 'arm': arm,
                          'work_dir': reference['work_dir'],
                          'workload': {k: reference['workload'][k] for k in ('name', 'requested_lines', 'modules')},
                          'reference': reference, 'scenarios': list(QUICK_SCENARIOS),
                          'fingerprint_ir': False, 'verification_scope': 'preflight-only'}
                row['workloads']['medium'][arm] = _launch(
                    dest, config, f'function-reuse-{index}-medium-{arm}', deadline=deadline, clock=clock)
                scaling.write_json(raw_path, raw)
            if clock() >= deadline:
                raise QuickDeadlineExceeded('Shared quick deadline expired between function-reuse workers')
        _require_clean_checkout()
        if clock() >= deadline:
            raise QuickDeadlineExceeded('Shared quick deadline expired at function-reuse completion')
        if verification_path.read_bytes() != verification_bytes or pins() != before:
            raise ValueError('Source/compiler/tool/preflight drift after function-reuse measurement')
        raw['phase'] = 'quick-function-reuse'
        raw['summaries'] = _function_reuse_summary(raw)
        scaling.write_json(raw_path, raw)
        report_path.write_text(_render_function_reuse(raw))
        return raw
    except BaseException as error:
        raw['phase'] = 'incomplete'
        raw['error'] = {'type': type(error).__name__, 'message': str(error)}
        scaling.write_json(raw_path, raw)
        raise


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
    parser.add_argument('phase', choices=('verify', 'measure', 'quick', 'quick-function-reuse'))
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--sizes', nargs='+', choices=tuple(SIZES), default=['medium'])
    parser.add_argument('--lines', type=int)
    parser.add_argument('--modules', type=int)
    parser.add_argument('--rounds', type=int, default=3)
    options = parser.parse_args(args)
    if options.phase == 'quick':
        quick(options.output_dir)
    elif options.phase == 'quick-function-reuse':
        quick_function_reuse(options.output_dir)
    elif options.phase == 'verify':
        prepare(options.output_dir, options.sizes, options.lines, options.modules)
    else:
        measure(options.output_dir, options.rounds)


if __name__ == '__main__':
    main()

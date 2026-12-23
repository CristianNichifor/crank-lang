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
import shutil
import statistics
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_scalability as scaling

ROOT = Path(__file__).resolve().parents[2]
SIZES = scaling.SIZES
ARMS = ('session', 'fresh')
FUNCTION_REUSE_ARMS = ('function-reuse', 'fresh-stable')
EMITTED_C_ARMS = ('emitted-c', 'fresh-stable')
EMITTED_C_ARTIFACT_KIND = 'emitted-c-artifact'
EMITTED_C_ARTIFACT_FORMAT = 'unified.emitted-c-artifact-benchmark.v1'
EMITTED_C_ARTIFACT_ARM = 'emitted-c-emit'
EMITTED_C_ARTIFACT_ARMS = (EMITTED_C_ARTIFACT_ARM, 'fresh-stable')
EMITTED_C_WORKLOAD_PROFILES = {
    'standard-50k': {'name': 'medium', 'requested_lines': 50_000},
    'hosted-10k': {'name': 'hosted-10k', 'requested_lines': 10_000},
    'hosted-100k': {'name': 'hosted-100k', 'requested_lines': 100_000},
}
SCENARIOS = scaling.EDIT_SCENARIOS
FORMAT = 'unified.semantic-session-benchmark.v1'
RSS_SCOPE = ('Whole worker process cumulative high-water RSS, including bootstrap, '
             'all compile scenarios, retained snapshot/returned IR and post-call '
             'canonical verification; not isolated per-call or cache-only memory.')
QUICK_SCENARIOS = ('cold', 'unchanged', 'leaf-body')
QUICK_DEADLINE_SECONDS = 300
QUICK_RSS_SCOPE = ('Whole worker process cumulative high-water RSS; measured workers '
                   'exclude canonical IR hashing (preflight fingerprints only).')
EMITTED_C_RSS_SCOPE = ('Whole worker process cumulative high-water RSS across compile and C emission; '
                       'timed workers exclude canonical IR and emitted-bundle hashing.')
EMITTED_C_ARTIFACT_RSS_SCOPE = (
    'Whole worker process cumulative high-water RSS across artifact-only emit or fresh-stable '
    'compile and C emission; timed workers exclude canonical IR and emitted-bundle hashing.')


def _windows_peak_working_set():
    """Return the current process's peak resident working set in bytes."""
    import ctypes

    # PROCESS_MEMORY_COUNTERS uses Windows DWORD and pointer-sized SIZE_T.
    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ('cb', ctypes.c_uint32),
            ('page_fault_count', ctypes.c_uint32),
            ('peak_working_set_size', ctypes.c_size_t),
            ('working_set_size', ctypes.c_size_t),
            ('quota_peak_paged_pool_usage', ctypes.c_size_t),
            ('quota_paged_pool_usage', ctypes.c_size_t),
            ('quota_peak_nonpaged_pool_usage', ctypes.c_size_t),
            ('quota_nonpaged_pool_usage', ctypes.c_size_t),
            ('pagefile_usage', ctypes.c_size_t),
            ('peak_pagefile_usage', ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    current_process = kernel32.GetCurrentProcess
    current_process.argtypes = []
    current_process.restype = ctypes.c_void_p
    get_memory_info = kernel32.K32GetProcessMemoryInfo
    get_memory_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(ProcessMemoryCounters), ctypes.c_uint32]
    get_memory_info.restype = ctypes.c_int32

    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    # GetCurrentProcess returns a pseudohandle that requires no cleanup.
    if not get_memory_info(current_process(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.peak_working_set_size


def _worker_peak_rss(scope):
    """Report one high-water mark in KiB, rounding partial KiB up."""
    platform = sys.platform
    if platform == 'win32':
        value = _windows_peak_working_set()
    elif platform == 'darwin' or platform.startswith('linux'):
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    else:
        raise ValueError(f'Unknown peak RSS unit on {platform}')
    if type(value) is not int or value < 0:
        raise ValueError('Invalid worker peak RSS')
    if not platform.startswith('linux'):
        value = (value + 1023) // 1024
    return {'value': value, 'unit': 'KiB', 'scope': scope}


def expected_workload_lines(requested_lines, modules):
    """Return the generator's newline-count for its exact arithmetic source shape."""
    rows = max(1, (requested_lines - 12 - modules * 8) // (modules * 3))
    # generic.crk contributes 2; each worker contributes 7+3*rows; main contributes
    # 6+2*modules newline characters. The generator's trailing newline is counted.
    return 8 + modules * (9 + 3 * rows)


def emitted_c_workload(profile):
    if profile not in EMITTED_C_WORKLOAD_PROFILES:
        raise ValueError(f'Unsupported emitted-C workload profile: {profile}')
    spec = dict(EMITTED_C_WORKLOAD_PROFILES[profile])
    spec['modules'] = max(2, spec['requested_lines'] // 250)
    spec['actual_lines'] = expected_workload_lines(spec['requested_lines'], spec['modules'])
    return spec


def emitted_c_rounds(profile):
    emitted_c_workload(profile)  # Reject unknown profiles before choosing a protocol.
    return 1 if profile == 'hosted-100k' else 3


def _emitted_c_scenarios(scenario, profile):
    if scenario == 'all':
        return QUICK_SCENARIOS
    if profile != 'hosted-100k' or scenario not in QUICK_SCENARIOS:
        raise ValueError('Single emitted-C scenarios require the hosted-100k workload profile')
    return (scenario,)


def _emitted_c_setup(scenarios, arm):
    """Split cache probes seed one real cold candidate request before warm/edit work."""
    return ('cold',) if (len(scenarios) == 1 and scenarios != ('cold',)
                         and arm in (EMITTED_C_ARMS[0], EMITTED_C_ARTIFACT_ARM)) else ()


# Buffering bounds for canonical_ir_sha256; neither affects the hashed bytes.
_CANONICAL_FRAME_BATCH = 4096
_CANONICAL_FRAME_CACHE = 1 << 16


def stats(values):
    if not values:
        raise ValueError('No observations')
    return {'median': statistics.median(values), 'min': min(values), 'max': max(values)}


def canonical_ir_sha256(ir):
    """Stream complete supported IR graphs, preserving aliases without repr.

    Object numbers follow deterministic insertion-order traversal. Active backedges
    fail closed; repeated completed objects emit references rather than duplicate
    potentially large subgraphs. No semantic/dynamic record fields are omitted.

    The byte stream is a sequence of ``<utf8 length>:<text>`` frames. Frames are
    buffered and hashed in batches, exact ``str``/``int`` leaves are framed without
    the general JSON encoder, and a record's field dictionary is walked in the
    record's own frame. Type names, object numbers and lengths are ASCII, so their
    frames are written without encoding them first. The frame of an immutable leaf
    (None, a bool, a float, a Ty, an Affine, or a tuple or frozenset of those) is
    kept under the leaf's id() while the leaf itself is held, and written again for
    every later visit of that same object; equal frame texts share one string. None
    of this changes a byte of the stream.

    A StaticTable has slots, so its field dictionary is built here. Each one is
    held until the traversal ends: object numbers are keyed by id(), and a freed
    dictionary's address can be handed to the next table's, which would then be
    written as a reference to the earlier table's fields instead of its own.
    """
    from crank_lang.semantics.affine import Affine
    from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
    from crank_lang.ir.ir import ProgramIR
    allowed = (ProgramIR, Node, Token, Ty, Affine, StaticTable)
    graph_types = allowed + (dict, list, tuple, set, frozenset)
    digest = hashlib.sha256()
    seen, active = {}, set()
    table_fields = []  # Keeps every StaticTable field dictionary's id() unique.
    frames = []
    append = frames.append
    escape = json.encoder.encode_basestring_ascii
    text_frames, int_frames = {}, {}
    count_frames = {}
    # id() -> frame. Each cached leaf is held, which keeps its id() from being reused.
    leaf_frames, held_leaves, shared_frames = {}, [], {}
    leaf_kinds = (bool, bytes, float, Ty, Affine)

    def flush():
        digest.update(''.join(frames).encode('utf-8'))
        frames.clear()

    def emit(value):
        append(str(len(value.encode('utf-8'))) + ':' + value)

    def count_frame(value):
        # Same text as emit(str(value)); decimal digits are one byte each.
        body = str(value)
        frame = str(len(body)) + ':' + body
        if len(count_frames) < _CANONICAL_FRAME_CACHE:
            count_frames[value] = frame
        return frame

    def leaf_frame(value, immutable):
        # Same text as emit(encoded_key(immutable)); escaped JSON is ASCII.
        body = encoded_key(immutable)
        frame = str(len(body)) + ':' + body
        if type(value) is not bytes and len(leaf_frames) < _CANONICAL_FRAME_CACHE:
            leaf_frames[id(value)] = shared_frames.setdefault(frame, frame)
            held_leaves.append(value)
        return frame

    name_frames = {}
    for graph_type in graph_types:
        emit(graph_type.__name__)
        name_frames[graph_type] = frames.pop()
    emit('ref')
    ref_frame = frames.pop()
    dict_frame = name_frames[dict]

    def text_frame(value):
        # Same text as encoded_key(['str', value]); escaped JSON is ASCII.
        body = '["str",' + escape(value) + ']'
        frame = str(len(body)) + ':' + body
        if len(text_frames) < _CANONICAL_FRAME_CACHE:
            text_frames[value] = frame
        return frame

    def int_frame(value):
        # Same text as encoded_key(['int', value]); JSON writes int.__repr__.
        body = '["int",' + int.__repr__(value) + ']'
        frame = str(len(body)) + ':' + body
        if len(int_frames) < _CANONICAL_FRAME_CACHE:
            int_frames[value] = frame
        return frame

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
        kind = type(value)
        if kind is str:
            append(text_frames.get(value) or text_frame(value))
            return
        if kind is int:
            append(int_frames.get(value) or int_frame(value))
            return
        if value is None or kind in leaf_kinds:
            append(leaf_frames.get(id(value)) or leaf_frame(value, key(value)))
            return
        if kind in (tuple, frozenset):
            cached = leaf_frames.get(id(value))
            if cached is not None:
                append(cached)
                return
            try:
                immutable = key(value)
            except TypeError:
                pass  # Mutable descendants still participate in graph aliases.
            else:
                append(leaf_frame(value, immutable))
                return
        if kind not in graph_types:
            raise TypeError('Unsupported IR field: ' + kind.__name__)
        identity = id(value)
        if identity in active:
            raise ValueError('Cycle in canonical IR graph')
        number = seen.get(identity)
        if number is not None:
            number = str(number)
            append(ref_frame); append(str(len(number)) + ':' + number)
            return
        number = len(seen)
        seen[identity] = number
        active.add(identity)
        number = str(number)
        append(name_frames[kind]); append(str(len(number)) + ':' + number)
        if len(frames) >= _CANONICAL_FRAME_BATCH:
            flush()
        record = None
        if kind in allowed:
            if kind is StaticTable:
                fields = {name: getattr(value, name) for name in StaticTable.__slots__}
                table_fields.append(fields)
            else:
                fields = vars(value)
            if type(fields) is not dict:
                visit(fields)  # Refuses it exactly like any other unsupported field.
                active.remove(identity)
                return
            # The field dictionary is a numbered graph object of its own.
            record, value, identity, kind = identity, fields, id(fields), dict
            if identity in active:
                raise ValueError('Cycle in canonical IR graph')
            number = seen.get(identity)
            if number is not None:
                number = str(number)
                append(ref_frame); append(str(len(number)) + ':' + number)
                active.remove(record)
                return
            number = len(seen)
            seen[identity] = number
            active.add(identity)
            number = str(number)
            append(dict_frame); append(str(len(number)) + ':' + number)
        count = len(value)
        append(count_frames.get(count) or count_frame(count))
        if kind is dict:
            for k, child in value.items():
                if type(k) is str:
                    append(text_frames.get(k) or text_frame(k))
                else:
                    visit(k)
                kind = type(child)
                if kind is str:
                    append(text_frames.get(child) or text_frame(child))
                elif kind is int:
                    append(int_frames.get(child) or int_frame(child))
                else:
                    visit(child)
        else:
            items = sorted(value, key=lambda k: encoded_key(key(k))) if kind in (set, frozenset) else value
            for child in items:
                kind = type(child)
                if kind is str:
                    append(text_frames.get(child) or text_frame(child))
                elif kind is int:
                    append(int_frames.get(child) or int_frame(child))
                else:
                    visit(child)
        active.remove(identity)
        if record is not None:
            active.remove(record)

    visit(ir)
    flush()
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
    from crank_lang.frontend.modules import compile_path
    from crank_lang.ir.ir import lower
    from crank_lang.frontend.frontend import Fault
    program, checker, diagnostics, sources = compile_path(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint, notes=d.notes)
    return lower(checker)


def compile_fresh_stable(path):
    """Fresh identity-aware lowering for the function-reuse comparison arm."""
    from crank_lang.frontend.modules import ModuleLoader
    from crank_lang.ir.ir import lower
    from crank_lang.frontend.frontend import Fault
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint, notes=d.notes)
    return lower(checker, stable_bindings=True)


def run_worker(config):
    """Private strict-bootstrap worker; never call through ordinary imports."""
    if config.get('benchmark_kind') in ('emitted-c', EMITTED_C_ARTIFACT_KIND):
        return run_emitted_c_worker(config)
    from crank_lang.incremental import semantic_session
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
        from crank_lang.incremental.incremental_functions import FunctionReuseSession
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
    result['peak_rss'] = _worker_peak_rss(RSS_SCOPE if config.get('fingerprint_ir', True) else QUICK_RSS_SCOPE)
    result['verification_scope'] = config.get('verification_scope', 'full')
    validate_worker(result, config.get('reference'))
    if session:
        session.close()
    if reuse_session:
        reuse_session.close()
    return result


def _emitted_bundle_sha256(source, manifest, native_header, native_modules, native_entry):
    bundle = [source, list(manifest.items()), native_header,
              list(native_modules.items()), native_entry]
    encoded = json.dumps(bundle, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def run_emitted_c_worker(config):
    """Strict worker timing compile plus C emission, never native linking."""
    from crank_lang.incremental import semantic_session
    if not semantic_session._BOOTSTRAPPED:
        raise RuntimeError('Worker requires the strict semantic source bootstrap')
    benchmark_kind = config.get('benchmark_kind')
    artifact_only = benchmark_kind == EMITTED_C_ARTIFACT_KIND
    candidate_arm = EMITTED_C_ARTIFACT_ARM if artifact_only else EMITTED_C_ARMS[0]
    candidate_arms = EMITTED_C_ARTIFACT_ARMS if artifact_only else EMITTED_C_ARMS
    if benchmark_kind not in ('emitted-c', EMITTED_C_ARTIFACT_KIND) or config.get('mode') not in ('verify', 'measure'):
        raise ValueError('Unsupported emitted-C worker mode')
    if config.get('arm') not in candidate_arms:
        raise ValueError('Unsupported emitted-C arm')
    scenarios = tuple(config.get('scenarios', QUICK_SCENARIOS))
    if scenarios != QUICK_SCENARIOS and (len(scenarios) != 1 or scenarios[0] not in QUICK_SCENARIOS):
        raise ValueError('Unsupported emitted-C worker scenario order')
    setup = _emitted_c_setup(scenarios, config['arm'])
    runtime = semantic_session._RUNTIME
    runtime.validate()
    compiler = json.loads(json.dumps(asdict(runtime.identity)))
    work = Path(config['work_dir']).resolve()
    if (work / 'bench').exists():
        shutil.rmtree(work / 'bench')
    workload = scaling.generate_workload(work, config['workload']['name'],
        lines=config['workload']['requested_lines'], modules=config['workload']['modules'])
    emission_session = None
    if config['arm'] == candidate_arm:
        from crank_lang.backends.c.emitted_c import CEmissionSession
        emission_session = CEmissionSession()
    result = {'phase': 'incomplete', 'benchmark_kind': benchmark_kind, 'arm': config['arm'],
              'work_dir': str(work),
              'workload': {'name': workload.name, 'requested_lines': workload.requested_lines,
                           'actual_lines': workload.lines, 'modules': workload.modules},
              'compiler': compiler, 'samples': [], 'scenario_order': list(scenarios),
              'verification_scope': config.get('verification_scope', 'full')}
    if artifact_only:
        result['format'] = EMITTED_C_ARTIFACT_FORMAT
        if config['arm'] == candidate_arm:
            result['candidate_coverage'] = 'complete-emitted-bundle'
    if len(scenarios) == 1:
        result['setup'] = []
    for index, scenario in enumerate(setup + scenarios):
        is_setup = index < len(setup)
        scaling.mutate(work, scenario)
        sources = scaling.inventory(work / 'bench')
        expected = None
        if not is_setup and config.get('reference'):
            expected = config['reference']['samples'][len(result['samples'])]
            if expected['scenario'] != scenario or expected['sources'] != sources:
                raise ValueError('Generated source/reference drift before emitted-C compilation')
        runtime.validate()
        started = time.perf_counter_ns() if config['mode'] == 'measure' and not is_setup else None
        emission = backend = None
        if emission_session is not None:
            if artifact_only:
                emission = emission_session.emit(workload.source, profile=config.get('profile', 'hosted'))
                ir = None
            else:
                emission = emission_session.compile(workload.source, profile=config.get('profile', 'hosted'))
                ir = emission.ir
            source, manifest = emission.source, emission.manifest
            native_header, native_modules, native_entry = (
                emission.native_header, emission.native_modules, emission.native_entry)
            reuse_counters = {'eligible_bodies_emitted': emission.eligible_bodies_emitted,
                              'reused_bodies': emission.body_hits}
        else:
            ir = compile_fresh_stable(workload.source)
            from crank_lang.backends.c.backend import CBackend
            backend = CBackend(ir, profile=config.get('profile', 'hosted'))
            source, manifest = backend.generate()
            native_header, native_modules, native_entry = (
                backend.native_header, backend.native_modules, backend.native_entry)
            reuse_counters = None
        duration = time.perf_counter_ns() - started if started is not None else None
        runtime.validate()
        if scaling.inventory(work / 'bench') != sources:
            raise ValueError('Source changed during emitted-C compilation')
        ir_fingerprint = bundle_fingerprint = None
        if not is_setup and config.get('fingerprint_ir', True):
            if ir is not None:
                ir_fingerprint = canonical_ir_sha256(ir)
            bundle_fingerprint = _emitted_bundle_sha256(
                source, manifest, native_header, native_modules, native_entry)
            if expected and ((ir_fingerprint is not None
                              and ir_fingerprint != expected.get('ir_sha256'))
                             or bundle_fingerprint != expected.get('emitted_bundle_sha256')):
                raise ValueError('Fresh-stable IR or complete emitted C bundle mismatch')
        sample = {'scenario': scenario, 'duration_ns': duration, 'sources': sources}
        if ir is not None:
            emitted_count = len(ir.functions) - (0 if reuse_counters is None else reuse_counters['reused_bodies'])
            sample['emission_counters'] = {'bodies_emitted': emitted_count,
                                           'bodies_reused': 0 if reuse_counters is None else reuse_counters['reused_bodies']}
        if reuse_counters is not None:
            sample['reuse_counters'] = reuse_counters
        if ir_fingerprint is not None:
            sample['ir_sha256'] = ir_fingerprint
        if bundle_fingerprint is not None:
            sample['emitted_bundle_sha256'] = bundle_fingerprint
        if is_setup:
            if 'reference_setup' in config and config['reference_setup'] != [sample]:
                raise ValueError('Cold setup differs from verified emitted-C setup')
            result['setup'].append(sample)
        else:
            result['samples'].append(sample)
        # Do not keep prior returned IR or emitted bundles alive across scenarios.
        del ir, source, manifest, native_header, native_modules, native_entry
        del emission, backend
        runtime.validate()
        if scaling.inventory(work / 'bench') != sources:
            raise ValueError('Source changed during emitted-C verification')
    runtime.validate()
    result['phase'] = 'measured' if config['mode'] == 'measure' else 'verified'
    rss_scope = EMITTED_C_ARTIFACT_RSS_SCOPE if artifact_only else EMITTED_C_RSS_SCOPE
    result['peak_rss'] = _worker_peak_rss(rss_scope)
    validate_emitted_worker(result, config.get('reference'))
    if emission_session is not None:
        emission_session.close()
    return result


def validate_emitted_worker(record, reference=None):
    scenarios = tuple(record.get('scenario_order', ()))
    split = len(scenarios) == 1 and scenarios[0] in QUICK_SCENARIOS
    artifact_only = record.get('benchmark_kind') == EMITTED_C_ARTIFACT_KIND
    candidate_arm = EMITTED_C_ARTIFACT_ARM if artifact_only else EMITTED_C_ARMS[0]
    candidate_arms = EMITTED_C_ARTIFACT_ARMS if artifact_only else EMITTED_C_ARMS
    expected_rss_scope = EMITTED_C_ARTIFACT_RSS_SCOPE if artifact_only else EMITTED_C_RSS_SCOPE
    if (record.get('phase') not in ('verified', 'measured')
            or record.get('benchmark_kind') not in ('emitted-c', EMITTED_C_ARTIFACT_KIND)
            or record.get('arm') not in candidate_arms
            or (not split and scenarios != QUICK_SCENARIOS)
            or [sample.get('scenario') for sample in record.get('samples', ())] != list(scenarios)):
        raise ValueError('Incomplete/unsupported emitted-C worker receipt')
    if artifact_only:
        if record.get('format') != EMITTED_C_ARTIFACT_FORMAT:
            raise ValueError('Invalid emitted-C artifact-only worker format')
        if record['arm'] == candidate_arm:
            if record.get('candidate_coverage') != 'complete-emitted-bundle':
                raise ValueError('Artifact-only candidate lacks complete-bundle coverage')
        elif 'candidate_coverage' in record:
            raise ValueError('Fresh-stable reference claims artifact-only candidate coverage')
    rss = record.get('peak_rss', {})
    if (rss.get('unit') != 'KiB' or type(rss.get('value')) is not int
            or rss['value'] < 0 or rss.get('scope') != expected_rss_scope):
        raise ValueError('Invalid emitted-C worker RSS evidence')
    scope = record.get('verification_scope', 'full')
    if scope not in ('full', 'preflight-only'):
        raise ValueError('Invalid emitted-C verification scope')
    for sample in record['samples']:
        if not sample.get('sources'):
            raise ValueError('Missing emitted-C source inventory')
        duration = sample.get('duration_ns')
        if record['phase'] == 'measured':
            if type(duration) is not int or duration <= 0:
                raise ValueError('Missing positive emitted-C duration')
        elif duration is not None:
            raise ValueError('Emitted-C preflight contains timing')
        if scope == 'preflight-only' and record['phase'] == 'measured':
            if 'ir_sha256' in sample or 'emitted_bundle_sha256' in sample:
                raise ValueError('Timed emitted-C worker must not fingerprint IR or bundle')
        elif artifact_only and record['arm'] == candidate_arm:
            if ('ir_sha256' in sample
                    or len(sample.get('emitted_bundle_sha256', '')) != 64):
                raise ValueError('Artifact-only preflight requires a complete bundle fingerprint and no IR claim')
        elif (len(sample.get('ir_sha256', '')) != 64
              or len(sample.get('emitted_bundle_sha256', '')) != 64):
            raise ValueError('Missing full emitted-C preflight fingerprints')
        if record['arm'] == candidate_arm:
            counters = sample.get('reuse_counters', {})
            if any(type(counters.get(field)) is not int or counters[field] < 0
                   for field in ('eligible_bodies_emitted', 'reused_bodies')):
                raise ValueError('Missing emitted-C body counters')
            if artifact_only and 'emission_counters' in sample:
                raise ValueError('Artifact-only candidate claims unavailable total body counters')
        elif 'reuse_counters' in sample:
            raise ValueError('Fresh-stable arm claims emitted-C cache counters')
        if not (artifact_only and record['arm'] == candidate_arm):
            emitted = sample.get('emission_counters', {})
            if (any(type(emitted.get(field)) is not int or emitted[field] < 0
                    for field in ('bodies_emitted', 'bodies_reused'))
                    or (record['arm'] == 'fresh-stable' and emitted['bodies_reused'] != 0)):
                raise ValueError('Missing or inconsistent emitted-C emission counters')
            if split and record['arm'] == candidate_arm and (
                    emitted['bodies_reused'] != counters['reused_bodies']
                    or emitted['bodies_emitted'] < counters['eligible_bodies_emitted']):
                raise ValueError('Split emitted-C reuse and emission counters disagree')
    if split:
        setup = record.get('setup')
        if not isinstance(setup, list) or [row.get('scenario') for row in setup] != list(
                _emitted_c_setup(scenarios, record['arm'])):
            raise ValueError('Missing or unexpected emitted-C cold setup')
        if setup:
            seed = setup[0]
            reuse = seed.get('reuse_counters', {})
            emission = seed.get('emission_counters', {})
            expected_seed_fields = {'scenario', 'sources', 'duration_ns', 'reuse_counters'}
            if not artifact_only:
                expected_seed_fields.add('emission_counters')
            if (set(seed) != expected_seed_fields or seed['duration_ns'] is not None
                    or type(reuse.get('eligible_bodies_emitted')) is not int or reuse['eligible_bodies_emitted'] < 1
                    or type(reuse.get('reused_bodies')) is not int or reuse['reused_bodies'] != 0
                    or (not artifact_only and (type(emission.get('bodies_emitted')) is not int
                        or emission['bodies_emitted'] < reuse['eligible_bodies_emitted']
                        or type(emission.get('bodies_reused')) is not int
                        or emission['bodies_reused'] != 0))):
                raise ValueError('Invalid or timed emitted-C cold setup')
            before, after = seed['sources'], record['samples'][0]['sources']
            changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
            if changed != (set() if scenarios == ('unchanged',) else {'worker0.crk'}) or before.keys() != after.keys():
                raise ValueError('Emitted-C target sources differ from the cold seed unexpectedly')
            target = record['samples'][0]
            counters = target['reuse_counters']
            if (reuse['eligible_bodies_emitted'] != counters['eligible_bodies_emitted'] + counters['reused_bodies']
                    or (not artifact_only and emission['bodies_emitted'] != (
                        target['emission_counters']['bodies_emitted']
                        + target['emission_counters']['bodies_reused']))):
                raise ValueError('Split emitted-C cold seed and target body counts disagree')
    else:
        if record['samples'][0]['sources'] != record['samples'][1]['sources']:
            raise ValueError('Unchanged emitted-C scenario changed sources')
        if record['samples'][1]['sources'] == record['samples'][2]['sources']:
            raise ValueError('Emitted-C leaf edit did not change sources')
    if reference:
        validate_emitted_worker(reference)
        if (reference['arm'] != 'fresh-stable'
                or record.get('benchmark_kind') != reference.get('benchmark_kind')
                or record['work_dir'] != reference['work_dir']
                or record['workload'] != reference['workload']
                or record['scenario_order'] != reference['scenario_order']
                or record['compiler'] != reference['compiler']):
            raise ValueError('Emitted-C reference path/workload/compiler drift')
        for sample, expected in zip(record['samples'], reference['samples']):
            if sample['sources'] != expected['sources']:
                raise ValueError('Emitted-C source drift from fresh-stable reference')
            if artifact_only and record['arm'] == candidate_arm:
                counters = sample['reuse_counters']
                if (counters['eligible_bodies_emitted'] + counters['reused_bodies']
                        > expected['emission_counters']['bodies_emitted']):
                    raise ValueError('Artifact-only eligible body counters exceed fresh function count')
            if artifact_only and split and record['arm'] == candidate_arm and record.get('setup'):
                setup_counters = record['setup'][0]['reuse_counters']
                if (setup_counters['eligible_bodies_emitted'] + setup_counters['reused_bodies']
                        > expected['emission_counters']['bodies_emitted']):
                    raise ValueError('Artifact-only setup counters exceed fresh function count')
            if split and not (artifact_only and record['arm'] == candidate_arm) and sum(
                    sample['emission_counters'][key] for key in ('bodies_emitted', 'bodies_reused')) != sum(
                    expected['emission_counters'][key] for key in ('bodies_emitted', 'bodies_reused')):
                raise ValueError('Split emitted-C arms disagree on the number of bodies')
            if record.get('verification_scope') != 'preflight-only':
                if artifact_only and record['arm'] == candidate_arm:
                    if sample['emitted_bundle_sha256'] != expected['emitted_bundle_sha256']:
                        raise ValueError('Artifact-only C bundle differs from fresh-stable reference')
                    continue
                if (sample['ir_sha256'] != expected['ir_sha256']
                        or sample['emitted_bundle_sha256'] != expected['emitted_bundle_sha256']):
                    raise ValueError('Emitted-C IR/bundle differs from fresh-stable reference')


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
        raise ValueError('Benchmark requires process peak RSS in KiB')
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
    command = [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/semantic_session.py'), str(Path(__file__).resolve()), '_worker', str(request), str(response)]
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
    if config.get('benchmark_kind') in ('emitted-c', EMITTED_C_ARTIFACT_KIND):
        validate_emitted_worker(receipt, config.get('reference'))
        if config.get('fingerprint_ir', True) is False and any(
                'emitted_bundle_sha256' in row for row in receipt.get('samples', [])):
            raise ValueError(f'Timed worker emitted forbidden emitted-bundle fingerprints ({label})')
    else:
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
    (dest / 'report.md').write_text(render(result), encoding='utf-8')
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
    expected_actual_lines = expected_workload_lines(SIZES['medium'], modules)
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
        (dest / 'report.md').write_text(render(raw), encoding='utf-8')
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
    actual = expected_workload_lines(SIZES['medium'], modules)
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
        report_path.write_text(_render_function_reuse(raw), encoding='utf-8')
        return raw
    except BaseException as error:
        raw['phase'] = 'incomplete'
        raw['error'] = {'type': type(error).__name__, 'message': str(error)}
        scaling.write_json(raw_path, raw)
        raise


def _emitted_c_preflight_valid(verification, dest, current_pins, *, scenario='all'):
    workload_profile = verification.get('workload_profile')
    try:
        workload_spec = emitted_c_workload(workload_profile)
        scenarios = list(_emitted_c_scenarios(scenario, workload_profile))
    except (ValueError, TypeError):
        return False
    if (verification.get('format') != FORMAT
            or verification.get('phase') != 'verify-emitted-c'
            or verification.get('pins') != current_pins
            or verification.get('scenario', 'all') != scenario
            or verification.get('scenario_order') != scenarios
            or verification.get('benchmark_kind') != 'emitted-c'):
        return False
    references, checks = verification.get('workloads'), verification.get('emitted_c_checks')
    if not isinstance(references, dict) or set(references) != {'medium'}:
        return False
    if not isinstance(checks, dict) or set(checks) != {'medium'}:
        return False
    reference, check = references['medium'], checks['medium']
    expected_work = str((dest / workload_profile / 'work').resolve())
    try:
        validate_emitted_worker(reference)
        validate_emitted_worker(check, reference)
    except (ValueError, KeyError, TypeError):
        return False
    if any(record.get('phase') != 'verified' or record.get('verification_scope') != 'full'
           for record in (reference, check)):
        return False
    workload = reference.get('workload', {})
    samples = check.get('samples', ())
    useful = True
    for row in samples:
        counters = row['reuse_counters']
        target = row['scenario']
        reused, emitted = counters['reused_bodies'], counters['eligible_bodies_emitted']
        useful &= (reused == 0 if target == 'cold' else reused > 0)
        if scenario != 'all':
            useful &= (emitted == 0 if target == 'unchanged' else emitted > 0)
    return (reference.get('arm') == 'fresh-stable' and check.get('arm') == 'emitted-c'
            and reference.get('work_dir') == expected_work and check.get('work_dir') == expected_work
            and reference.get('scenario_order') == scenarios
            and check.get('scenario_order') == scenarios
            and workload == workload_spec
            and useful)


def _emitted_c_artifact_preflight_valid(verification, dest, current_pins, *, scenario='all'):
    workload_profile = verification.get('workload_profile')
    try:
        workload_spec = emitted_c_workload(workload_profile)
        scenarios = list(_emitted_c_scenarios(scenario, workload_profile))
    except (ValueError, TypeError):
        return False
    if (verification.get('format') != EMITTED_C_ARTIFACT_FORMAT
            or verification.get('phase') != 'verify-emitted-c-artifact'
            or verification.get('pins') != current_pins
            or verification.get('scenario', 'all') != scenario
            or verification.get('scenario_order') != scenarios
            or verification.get('benchmark_kind') != EMITTED_C_ARTIFACT_KIND):
        return False
    references, checks = verification.get('workloads'), verification.get('emitted_c_checks')
    if (not isinstance(references, dict) or set(references) != {'medium'}
            or not isinstance(checks, dict) or set(checks) != {'medium'}):
        return False
    reference, check = references['medium'], checks['medium']
    expected_work = str((dest / workload_profile / 'artifact-work').resolve())
    try:
        validate_emitted_worker(reference)
        validate_emitted_worker(check, reference)
    except (ValueError, KeyError, TypeError):
        return False
    if any(record.get('phase') != 'verified' or record.get('verification_scope') != 'full'
           for record in (reference, check)):
        return False
    if (reference.get('arm') != 'fresh-stable'
            or check.get('arm') != EMITTED_C_ARTIFACT_ARM
            or reference.get('work_dir') != expected_work
            or check.get('work_dir') != expected_work
            or reference.get('workload') != workload_spec
            or check.get('workload') != workload_spec
            or reference.get('scenario_order') != scenarios
            or check.get('scenario_order') != scenarios
            or reference.get('compiler') != check.get('compiler')):
        return False
    useful = True
    for candidate, fresh in zip(check.get('samples', ()), reference.get('samples', ())):
        if candidate['sources'] != fresh['sources']:
            return False
        if candidate.get('emitted_bundle_sha256') != fresh.get('emitted_bundle_sha256'):
            return False
        counters = candidate['reuse_counters']
        scenario_name = candidate['scenario']
        reused = counters['reused_bodies']
        useful &= (reused == 0 if scenario_name == 'cold' else reused > 0)
        if scenario_name == 'cold':
            useful &= counters['eligible_bodies_emitted'] > 0
        if scenario != 'all':
            emitted = counters['eligible_bodies_emitted']
            useful &= (emitted == 0 if scenario_name == 'unchanged' else emitted > 0)
    return useful


def _emitted_c_artifact_summary(report):
    profile = report.get('workload_profile', 'standard-50k')
    scenario = report.get('scenario', 'all')
    scenarios = _emitted_c_scenarios(scenario, profile)
    rounds = emitted_c_rounds(profile)
    if (report.get('format') != EMITTED_C_ARTIFACT_FORMAT
            or report.get('phase') != 'quick-emitted-c-artifact'
            or len(report.get('rounds', ())) != rounds):
        raise ValueError(f'Artifact-only summary requires {rounds} complete paired rounds')
    verification = report.get('verification', {})
    if (verification.get('format') != EMITTED_C_ARTIFACT_FORMAT
            or profile != verification.get('workload_profile')
            or scenario != verification.get('scenario', 'all')
            or list(scenarios) != report.get('scenario_order')
            or list(scenarios) != verification.get('scenario_order')):
        raise ValueError('Artifact-only report differs from its verified workload')
    reference = verification['workloads']['medium']
    observations = {arm: {target: [] for target in scenarios}
                    for arm in EMITTED_C_ARTIFACT_ARMS}
    reuse_rows = {target: [] for target in scenarios}
    for row in report['rounds']:
        workloads = row.get('workloads', {}).get('medium', {})
        if set(workloads) != set(EMITTED_C_ARTIFACT_ARMS):
            raise ValueError('Incomplete artifact-only paired round')
        for arm in EMITTED_C_ARTIFACT_ARMS:
            record = workloads[arm]
            validate_emitted_worker(record, reference)
            if record.get('phase') != 'measured' or record.get('verification_scope') != 'preflight-only':
                raise ValueError('Artifact-only summary requires timed preflight-only receipts')
            verified = (verification['emitted_c_checks']['medium']
                        if arm == EMITTED_C_ARTIFACT_ARM else reference)
            if scenario != 'all' and record.get('setup') != verified.get('setup'):
                raise ValueError('Artifact-only timed setup differs from exact preflight')
            for index, target in enumerate(scenarios):
                actual_sample, verified_sample = record['samples'][index], verified['samples'][index]
                expected_fields = (('reuse_counters',) if arm == EMITTED_C_ARTIFACT_ARM
                                   else ('emission_counters',))
                if any(actual_sample.get(field) != verified_sample.get(field)
                       for field in expected_fields):
                    raise ValueError('Artifact-only timed counters differ from exact preflight')
                observations[arm][target].append(actual_sample['duration_ns'])
                if arm == EMITTED_C_ARTIFACT_ARM:
                    reuse_rows[target].append(actual_sample['reuse_counters'])
    compile_rows, paired, reuse_counts = [], [], []
    for target in scenarios:
        for arm in EMITTED_C_ARTIFACT_ARMS:
            compile_rows.append({'scenario': target, 'arm': arm,
                                 'ns': stats(observations[arm][target])})
        paired.append({'scenario': target, 'pairs': rounds,
                       'emitted_c_artifact_over_fresh_stable': stats([
                           candidate / fresh for candidate, fresh in zip(
                               observations[EMITTED_C_ARTIFACT_ARM][target],
                               observations['fresh-stable'][target])])})
        if any(item != reuse_rows[target][0] for item in reuse_rows[target][1:]):
            raise ValueError('Artifact-only body counters vary across rounds')
        reuse_counts.append({'scenario': target, **reuse_rows[target][0]})
    rss_rows = []
    for arm in EMITTED_C_ARTIFACT_ARMS:
        rss_rows.append({'arm': arm, 'KiB': stats([
            row['workloads']['medium'][arm]['peak_rss']['value'] for row in report['rounds']])})
    return {'compile_plus_emission': compile_rows, 'paired': paired,
            'peak_rss': rss_rows, 'reuse_counters': reuse_counts}


def _render_emitted_c_artifact(report):
    summary = _emitted_c_artifact_summary(report)
    requested = report['verification']['workloads']['medium']['workload']['requested_lines']
    sampling = ('One exploratory paired round only: no repeatability or reliable percentage-speedup claim.'
                if emitted_c_rounds(report['workload_profile']) == 1 else
                'Three paired rounds are descriptive, not confidence intervals.')
    scenario = report.get('scenario', 'all')
    sequence = ('cold, unchanged, then leaf-body edit' if scenario == 'all'
                else f'isolated `{scenario}` scenario')
    lines = [
        '# Emitted C artifact-only comparison', '',
        f"benchmark_scalability workload profile `{report['workload_profile']}` ({requested} requested lines); {sequence}.",
        'The candidate uses `CEmissionSession.emit()` and returns the complete C bundle without exposing IR. The fresh-stable reference lowers and emits C with `CBackend.generate()`. Preflight fingerprints the full fresh-reference IR and complete ordered C bundle, then requires the artifact-only candidate bundle to match exactly. Timings cover compile plus C emission; they exclude native compilation, linking, execution, and fingerprints.',
        sampling,
        '', '| Scenario | Arm | Seconds median [min–max] |', '| --- | --- | ---: |']
    if scenario in ('unchanged', 'leaf-body'):
        lines.insert(4, 'Only the named request is timed. The candidate seeds its artifact cache with one untimed cold `emit()` before that request; the fresh arm runs only the named source state. Whole-worker RSS includes setup.')
    for row in summary['compile_plus_emission']:
        values = row['ns']
        lines.append(f'| {row["scenario"]} | {row["arm"]} | {values["median"]/1e9:.3f} [{values["min"]/1e9:.3f}–{values["max"]/1e9:.3f}] |')
    lines += ['', '| Scenario | Artifact-only / fresh-stable ratio [min–max] |', '| --- | ---: |']
    for row in summary['paired']:
        values = row['emitted_c_artifact_over_fresh_stable']
        lines.append(f'| {row["scenario"]} | {values["median"]:.3f} [{values["min"]:.3f}–{values["max"]:.3f}] |')
    lines += ['', '| Arm | Worker peak RSS KiB median [min–max] |', '| --- | ---: |']
    for row in summary['peak_rss']:
        values = row['KiB']
        lines.append(f'| {row["arm"]} | {values["median"]:.0f} [{values["min"]:.0f}–{values["max"]:.0f}] |')
    lines += ['', '| Scenario | Eligible C bodies emitted | C bodies reused |', '| --- | ---: | ---: |']
    for row in summary['reuse_counters']:
        lines.append(f'| {row["scenario"]} | {row["eligible_bodies_emitted"]} | {row["reused_bodies"]} |')
    lines += ['', EMITTED_C_ARTIFACT_RSS_SCOPE,
              'The candidate receipt makes no IR fingerprint claim; the full IR fingerprint belongs to the fresh-stable preflight reference. Complete ordered C bundles were compared before measurement. ' + sampling, '']
    return '\n'.join(lines)


def _emitted_c_summary(report):
    profile = report.get('workload_profile', 'standard-50k')
    scenario = report.get('scenario', 'all')
    scenarios = _emitted_c_scenarios(scenario, profile)
    rounds = emitted_c_rounds(profile)
    if report.get('phase') != 'quick-emitted-c' or len(report.get('rounds', ())) != rounds:
        raise ValueError(f'Emitted-C summary requires {rounds} complete paired rounds for this profile')
    verification = report.get('verification', {})
    if (profile != verification.get('workload_profile') or scenario != verification.get('scenario', 'all')
            or list(scenarios) != report.get('scenario_order') or list(scenarios) != verification.get('scenario_order')):
        raise ValueError('Emitted-C report profile differs from its verified workload')
    observations = {arm: {target: [] for target in scenarios} for arm in EMITTED_C_ARMS}
    counters = {arm: {target: [] for target in scenarios} for arm in EMITTED_C_ARMS}
    for row in report['rounds']:
        workloads = row.get('workloads', {}).get('medium', {})
        if set(workloads) != set(EMITTED_C_ARMS):
            raise ValueError('Incomplete emitted-C paired round')
        for arm in EMITTED_C_ARMS:
            record = workloads[arm]
            reference = verification['workloads']['medium']
            validate_emitted_worker(record, reference)
            if record.get('phase') != 'measured' or record.get('verification_scope') != 'preflight-only':
                raise ValueError('Emitted-C summary requires timed preflight-only receipts')
            if scenario != 'all':
                verified = verification['emitted_c_checks']['medium'] if arm == 'emitted-c' else reference
                if record['setup'] != verified['setup'] or any(
                        record['samples'][0].get(field) != verified['samples'][0].get(field)
                        for field in ('reuse_counters', 'emission_counters')):
                    raise ValueError('Split timed counters or setup differ from exact preflight')
            for index, target in enumerate(scenarios):
                observations[arm][target].append(record['samples'][index]['duration_ns'])
                counters[arm][target].append(record['samples'][index]['emission_counters'])
    compile_rows, paired, emission_rows, reuse_rows = [], [], [], []
    for scenario in scenarios:
        for arm in EMITTED_C_ARMS:
            compile_rows.append({'scenario': scenario, 'arm': arm, 'ns': stats(observations[arm][scenario])})
            if any(item != counters[arm][scenario][0] for item in counters[arm][scenario][1:]):
                raise ValueError('Emitted-C body counters vary across rounds')
            emission_rows.append({'scenario': scenario, 'arm': arm, **counters[arm][scenario][0]})
        paired.append({'scenario': scenario, 'pairs': rounds,
                       'emitted_c_over_fresh_stable': stats([
                           a / b for a, b in zip(observations['emitted-c'][scenario],
                                                 observations['fresh-stable'][scenario])])})
        hit_rows = [row['samples'][scenarios.index(scenario)]['reuse_counters']
                    for row in [round_['workloads']['medium']['emitted-c'] for round_ in report['rounds']]]
        if any(item != hit_rows[0] for item in hit_rows[1:]):
            raise ValueError('Emitted-C reuse counters vary across rounds')
        reuse_rows.append({'scenario': scenario, **hit_rows[0]})
    rss_rows = []
    for arm in EMITTED_C_ARMS:
        rss_rows.append({'arm': arm, 'KiB': stats([
            row['workloads']['medium'][arm]['peak_rss']['value'] for row in report['rounds']])})
    return {'compile_plus_emission': compile_rows, 'paired': paired, 'peak_rss': rss_rows,
            'emission_counters': emission_rows, 'reuse_counters': reuse_rows}


def _render_emitted_c(report):
    summary = _emitted_c_summary(report)
    requested = report['verification']['workloads']['medium']['workload']['requested_lines']
    sampling = ('One exploratory paired round only: no repeatability or reliable percentage-speedup claim.'
                if emitted_c_rounds(report['workload_profile']) == 1 else
                'Three paired rounds are descriptive, not confidence intervals.')
    scenario = report.get('scenario', 'all')
    sequence = 'cold, unchanged, then leaf-body edit' if scenario == 'all' else f'isolated `{scenario}` scenario'
    lines = [
        '# Emitted C comparison', '',
        f"benchmark_scalability workload profile `{report['workload_profile']}` ({requested} requested lines); {sequence}.",
        'The candidate uses CEmissionSession; fresh-stable lowers and emits C with CBackend for each state. Timings cover frontend compile plus C emission. They exclude native compilation, linking, and program execution.',
        sampling,
        '', '| Scenario | Arm | Seconds median [min–max] |', '| --- | --- | ---: |']
    if scenario in ('unchanged', 'leaf-body'):
        lines.insert(4, 'Only the named call is timed. The candidate builds its cache with one untimed cold '
                        'compile before the named call. The fresh arm runs only the named source state. '
                        'Whole-worker RSS includes any setup.')
    for row in summary['compile_plus_emission']:
        s = row['ns']
        lines.append(f'| {row["scenario"]} | {row["arm"]} | {s["median"]/1e9:.3f} [{s["min"]/1e9:.3f}–{s["max"]/1e9:.3f}] |')
    lines += ['', '| Scenario | Emitted C / fresh-stable ratio [min–max] |', '| --- | ---: |']
    for row in summary['paired']:
        s = row['emitted_c_over_fresh_stable']
        lines.append(f'| {row["scenario"]} | {s["median"]:.3f} [{s["min"]:.3f}–{s["max"]:.3f}] |')
    lines += ['', '| Arm | Worker peak RSS KiB median [min–max] |', '| --- | ---: |']
    for row in summary['peak_rss']:
        s = row['KiB']
        lines.append(f'| {row["arm"]} | {s["median"]:.0f} [{s["min"]:.0f}–{s["max"]:.0f}] |')
    lines += ['', '| Scenario | Arm | Bodies emitted | Bodies reused |', '| --- | --- | ---: | ---: |']
    for row in summary['emission_counters']:
        lines.append(f'| {row["scenario"]} | {row["arm"]} | {row["bodies_emitted"]} | {row["bodies_reused"]} |')
    lines += ['', '| Scenario | Eligible bodies emitted | Reused bodies |', '| --- | ---: | ---: |']
    for row in summary['reuse_counters']:
        lines.append(f'| {row["scenario"]} | {row["eligible_bodies_emitted"]} | {row["reused_bodies"]} |')
    lines += ['', EMITTED_C_RSS_SCOPE,
              'Complete canonical IR and ordered emitted-bundle fingerprints were compared to fresh-stable preflight. Timed workers omit both fingerprints. ' + sampling, '']
    return '\n'.join(lines)


def quick_emitted_c(dest, *, workload_profile='standard-50k', scenario='all',
                    deadline_seconds=QUICK_DEADLINE_SECONDS, clock=time.monotonic):
    """Bounded emitted-C comparison; standard-50k remains the default workload."""
    return _quick_emitted_c(dest, workload_profile=workload_profile, scenario=scenario,
                            deadline_seconds=deadline_seconds, clock=clock,
                            artifact_only=False)


def quick_emitted_c_artifact(dest, *, workload_profile='standard-50k', scenario='all',
                             deadline_seconds=QUICK_DEADLINE_SECONDS, clock=time.monotonic):
    """Bounded comparison for the artifact-only CEmissionSession.emit() path."""
    return _quick_emitted_c(dest, workload_profile=workload_profile, scenario=scenario,
                            deadline_seconds=deadline_seconds, clock=clock,
                            artifact_only=True)


def _quick_emitted_c(dest, *, workload_profile, scenario, deadline_seconds, clock,
                     artifact_only):
    if (type(deadline_seconds) not in (int, float) or not math.isfinite(deadline_seconds)
            or deadline_seconds <= 0 or deadline_seconds > QUICK_DEADLINE_SECONDS):
        raise ValueError('Quick deadline must be finite, positive and at most 300 seconds')
    workload_spec = emitted_c_workload(workload_profile)
    scenarios = list(_emitted_c_scenarios(scenario, workload_profile))
    benchmark_kind = EMITTED_C_ARTIFACT_KIND if artifact_only else 'emitted-c'
    benchmark_format = EMITTED_C_ARTIFACT_FORMAT if artifact_only else FORMAT
    candidate_arm = EMITTED_C_ARTIFACT_ARM if artifact_only else EMITTED_C_ARMS[0]
    candidate_arms = EMITTED_C_ARTIFACT_ARMS if artifact_only else EMITTED_C_ARMS
    benchmark_phase = 'quick-emitted-c-artifact' if artifact_only else 'quick-emitted-c'
    verification_phase = 'verify-emitted-c-artifact' if artifact_only else 'verify-emitted-c'
    prefix = 'emitted-c-artifact' if artifact_only else 'emitted-c'
    preflight_check = (_emitted_c_artifact_preflight_valid if artifact_only
                       else _emitted_c_preflight_valid)
    render_report = _render_emitted_c_artifact if artifact_only else _render_emitted_c
    dest = Path(dest).resolve()
    work_dir = dest / workload_profile / ('artifact-work' if artifact_only else 'work')
    dest.mkdir(parents=True, exist_ok=True)
    verification_path = dest / f'{prefix}-verification.json'
    raw_path, report_path = dest / f'{prefix}-raw.json', dest / f'{prefix}-report.md'
    if raw_path.exists() or report_path.exists():
        raise ValueError('Emitted-C benchmark evidence already exists')
    deadline = clock() + deadline_seconds
    before = pins()
    rss_scope = EMITTED_C_ARTIFACT_RSS_SCOPE if artifact_only else EMITTED_C_RSS_SCOPE
    raw = {'format': benchmark_format, 'phase': 'incomplete',
           'mode': benchmark_phase, 'benchmark_kind': benchmark_kind,
           'deadline_seconds': deadline_seconds,
           'workload_profile': workload_profile,
           'verification_scope': 'preflight-only', 'scenario_order': scenarios,
           'rss_scope': rss_scope, 'rounds': []}
    if scenario != 'all':
        raw['scenario'] = scenario
    scaling.write_json(raw_path, raw)
    verification_bytes = None
    try:
        _require_clean_checkout()
        if verification_path.exists():
            if scenario != 'all':
                raise ValueError('A split emitted-C scenario requires a fresh exact preflight')
            verification_bytes = verification_path.read_bytes()
            verification = json.loads(verification_bytes)
            if verification.get('workload_profile') != workload_profile:
                raise ValueError('Existing emitted-C preflight uses a different workload profile')
            if not preflight_check(verification, dest, before, scenario=scenario):
                raise ValueError('Existing emitted-C preflight does not match exact pins, workload, hits or paths')
        else:
            verification = {'format': benchmark_format, 'phase': 'incomplete',
                            'benchmark_kind': benchmark_kind,
                            'workload_profile': workload_profile,
                            'pins': before, 'workloads': {}, 'emitted_c_checks': {},
                            'scenario_order': scenarios}
            if scenario != 'all':
                verification['scenario'] = scenario
            scaling.write_json(verification_path, verification)
            config = {'mode': 'verify', 'benchmark_kind': benchmark_kind,
                      'work_dir': str(work_dir),
                      'workload': {key: workload_spec[key]
                                   for key in ('name', 'requested_lines', 'modules')},
                      'scenarios': scenarios, 'fingerprint_ir': True}
            verification['workloads']['medium'] = _launch(
                dest, {**config, 'arm': 'fresh-stable'}, f'{prefix}-verify-fresh', deadline=deadline, clock=clock)
            scaling.write_json(verification_path, verification)
            verification['emitted_c_checks']['medium'] = _launch(
                dest, {**config, 'arm': candidate_arm, 'reference': verification['workloads']['medium']},
                f'{prefix}-verify-cache', deadline=deadline, clock=clock)
            scaling.write_json(verification_path, verification)
            verification['phase'] = verification_phase
            if not preflight_check(verification, dest, before, scenario=scenario):
                expected_workload = workload_spec
                observed = verification.get('workloads', {}).get('medium', {}).get('workload')
                candidate = verification.get('emitted_c_checks', {}).get('medium', {})
                hits = [sample.get('reuse_counters', {}).get('reused_bodies')
                        for sample in candidate.get('samples', ())]
                raise ValueError('Emitted-C preflight did not demonstrate exact bundle parity/useful body reuse; '
                                 f'workload expected={expected_workload}, observed={observed}, '
                                 f'candidate body hits={hits}')
            if pins() != before:
                raise ValueError('Compiler/tool drift during emitted-C preflight')
            verification_bytes = json.dumps(verification, sort_keys=True, indent=2).encode('utf-8') + b'\n'
            verification_path.write_bytes(verification_bytes)
        if not verification_bytes:
            verification_bytes = verification_path.read_bytes()
        raw['verification'] = verification
        raw['verification_sha256'] = scaling.sha256(verification_bytes)
        scaling.write_json(raw_path, raw)
        reference = verification['workloads']['medium']
        for index in range(emitted_c_rounds(workload_profile)):
            row = {'round': index,
                   'arm_order': list(candidate_arms if index % 2 == 0 else reversed(candidate_arms)),
                   'workloads': {'medium': {}}}
            raw['rounds'].append(row)
            for arm in row['arm_order']:
                config = {'mode': 'measure', 'benchmark_kind': benchmark_kind, 'arm': arm,
                          'work_dir': reference['work_dir'],
                          'workload': {k: reference['workload'][k] for k in ('name', 'requested_lines', 'modules')},
                          'reference': reference, 'scenarios': scenarios,
                          'fingerprint_ir': False, 'verification_scope': 'preflight-only'}
                if scenario != 'all' and arm == candidate_arm:
                    config['reference_setup'] = verification['emitted_c_checks']['medium']['setup']
                row['workloads']['medium'][arm] = _launch(
                    dest, config, f'{prefix}-{index}-medium-{arm}', deadline=deadline, clock=clock)
                scaling.write_json(raw_path, raw)
            if clock() >= deadline:
                raise QuickDeadlineExceeded('Shared quick deadline expired between emitted-C workers')
        _require_clean_checkout()
        if clock() >= deadline:
            raise QuickDeadlineExceeded('Shared quick deadline expired at emitted-C completion')
        if verification_path.read_bytes() != verification_bytes or pins() != before:
            raise ValueError('Source/compiler/tool/preflight drift after emitted-C measurement')
        raw['phase'] = benchmark_phase
        raw['summaries'] = (_emitted_c_artifact_summary(raw) if artifact_only
                            else _emitted_c_summary(raw))
        markdown = render_report(raw)
        if clock() >= deadline:
            raise QuickDeadlineExceeded('Shared quick deadline expired while checking final emitted-C evidence')
        scaling.write_json(raw_path, raw)
        report_path.write_text(markdown, encoding='utf-8')
        return raw
    except BaseException as error:
        raw['phase'] = 'incomplete'
        raw.pop('summaries', None)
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
    parser.add_argument('phase', choices=('verify', 'measure', 'quick', 'quick-function-reuse',
                                         'quick-emitted-c', 'quick-emitted-c-artifact'))
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--sizes', nargs='+', choices=tuple(SIZES), default=['medium'])
    parser.add_argument('--lines', type=int)
    parser.add_argument('--modules', type=int)
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--workload-profile', choices=tuple(EMITTED_C_WORKLOAD_PROFILES),
                        default='standard-50k')
    parser.add_argument('--scenario', choices=('all', *QUICK_SCENARIOS), default='all')
    options = parser.parse_args(args)
    if options.scenario != 'all' and (options.phase not in ('quick-emitted-c', 'quick-emitted-c-artifact')
                                      or options.workload_profile != 'hosted-100k'):
        parser.error('Single scenarios require an emitted-C quick phase with the hosted-100k workload profile')
    if options.phase == 'quick':
        quick(options.output_dir)
    elif options.phase == 'quick-function-reuse':
        quick_function_reuse(options.output_dir)
    elif options.phase == 'quick-emitted-c':
        quick_emitted_c(options.output_dir, workload_profile=options.workload_profile, scenario=options.scenario)
    elif options.phase == 'quick-emitted-c-artifact':
        quick_emitted_c_artifact(options.output_dir, workload_profile=options.workload_profile,
                                 scenario=options.scenario)
    elif options.phase == 'verify':
        prepare(options.output_dir, options.sizes, options.lines, options.modules)
    else:
        measure(options.output_dir, options.rounds)


if __name__ == '__main__':
    main()

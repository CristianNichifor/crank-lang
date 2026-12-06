"""Local-only Direct Wasm cache comparison; verification never consults clocks."""
import argparse
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import random
import shutil
import subprocess
import sys
import time
from unittest.mock import patch

import benchmark_borrowing as borrowing
import benchmark_config_arena as arena
import benchmark_optimizations as support

ROOT = Path(__file__).resolve().parent
VARIANTS = ('baseline', 'candidate')
FUNCTIONS = borrowing.FUNCTIONS
TARGETS = ('read_phase', 'read_phase_clone')
SEED = arena.SEED
ROUNDS = 9


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + '\n')


def state():
    def git(*args):
        return subprocess.run(['git', '-C', ROOT, *args], check=True,
                              capture_output=True, text=True).stdout
    paths = git('ls-files', '--cached', '--others', '--exclude-standard', '-z').split('\0')
    return {'head': git('rev-parse', 'HEAD').strip(), 'dirty': git('status', '--porcelain'),
            'sources': {p: sha(ROOT / p) for p in sorted(set(paths)) if p and (ROOT / p).is_file()}}


def instruction_counts(code):
    """Decode emitted core opcodes; never count immediate bytes as loads."""
    from wasm_binary import OP
    names = {value[0]: name for name, value in OP.items() if len(value) == 1}
    at, counts = 0, Counter()
    def leb():
        nonlocal at
        value = shift = 0
        for _ in range(10):
            if at >= len(code):
                raise ValueError('Truncated instruction immediate')
            byte = code[at]; at += 1
            value |= (byte & 127) << shift
            if not byte & 128:
                return value
            shift += 7
        raise ValueError('Invalid instruction immediate')
    while at < len(code):
        opcode = code[at]; at += 1
        if opcode == 0xfc:
            sub = leb()
            if sub in (10, 11):
                name = 'memory.copy' if sub == 10 else 'memory.fill'
                for _ in range(2 if sub == 10 else 1): leb()
            elif sub < 8:
                name = 'saturating-conversion'
            else:
                raise ValueError(f'Unsupported diagnostic opcode fc/{sub}')
        else:
            if opcode not in names:
                raise ValueError(f'Unsupported diagnostic opcode {opcode:x}')
            name = names[opcode]
            if opcode in (2, 3, 4, 12, 13, 16, 32, 33, 34, 35, 36, 63, 64, 65, 66):
                leb()
            elif opcode == 14:
                for _ in range(leb() + 1): leb()
            elif 0x28 <= opcode <= 0x3e:
                leb(); leb()
            elif opcode in (67, 68):
                at += 4 if opcode == 67 else 8
                if at > len(code): raise ValueError('Truncated floating immediate')
        counts[name] += 1
    return dict(sorted(counts.items()))


def build_variant(destination, variant):
    """Run from the common immutable snapshot in a separate Python process."""
    from conformance import checked
    from direct_wasm import DirectWasmBackend
    import direct_wasm_memory as memory
    ir = checked(ROOT / borrowing.PROGRAM)
    proof = borrowing.audit_read_kernel(ir)
    diagnostics, active = {}, {}
    emitter_type = memory.MemoryEmitter
    generate, statement, for_loop, element = (emitter_type.generate, emitter_type.emit_statement,
                                              emitter_type.for_loop, emitter_type.cached_element)
    def emit(emitter):
        row = {'selected': [{'binding': b, 'name': ir.binding_info[b]['name']}
                            for b in sorted(emitter.local_slice_candidates)],
               'initialized': [], 'readonly_for_consumed': []}
        diagnostics[emitter.fn.value] = row
        code = generate(emitter)
        row.update(code_sha256=hashlib.sha256(code).hexdigest(), code_bytes=len(code),
                   locals=len(emitter.locals), frame_bytes=emitter.frame_size,
                   instructions=instruction_counts(code))
        return code
    def bind(emitter, node):
        code = statement(emitter, node)
        identity = node.attrs.get('binding')
        if node.kind == 'bind' and identity in emitter.local_slice_candidates and identity in emitter.slice_fields:
            diagnostics[emitter.fn.value]['initialized'].append(identity)
        return code
    def loop(emitter, node):
        previous = active.get(id(emitter))
        source = node.children[0]
        identity = source.attrs.get('binding') if source.kind == 'name' else None
        if (not node.attrs['mutable'] and node.attrs.get('borrow_alias')
                and identity in emitter.local_slice_candidates):
            active[id(emitter)] = (identity, emitter.cached_slice(source))
        else:
            active.pop(id(emitter), None)
        try:
            return for_loop(emitter, node)
        finally:
            if previous is None: active.pop(id(emitter), None)
            else: active[id(emitter)] = previous
    def cached(emitter, fields, ty, index):
        context = active.get(id(emitter))
        if context is not None and context[1] == fields:
            diagnostics[emitter.fn.value]['readonly_for_consumed'].append(context[0])
        return element(emitter, fields, ty, index)
    with ExitStack() as stack:
        if variant == 'baseline':
            stack.enter_context(patch.object(memory, 'local_slice_bindings', return_value=set()))
        for name, method in (('generate', emit), ('emit_statement', bind),
                             ('for_loop', loop), ('cached_element', cached)):
            stack.enter_context(patch.object(emitter_type, name, method))
        binary, manifest = DirectWasmBackend(ir).generate()
    destination.mkdir(parents=True)
    (destination / 'module.wasm').write_bytes(binary)
    write_json(destination / 'module.json', manifest)
    write_json(destination / 'module.ir.json', ir.dump())
    write_json(destination / 'diagnostics.json', {'functions': diagnostics, 'read_kernel_audit': proof,
        'scope': 'Static emitted instructions; not dynamic counts or causal timing evidence',
        'control': 'Only local_slice_bindings disabled' if variant == 'baseline' else 'Local caching enabled'})


def runtime_identity():
    import wasmtime
    distribution = importlib.metadata.distribution('wasmtime')
    files = {}
    for relative in distribution.files or ():
        path = Path(distribution.locate_file(relative)).resolve()
        if path.is_file() and path.suffix != '.pyc' and '__pycache__' not in path.parts:
            files[str(path)] = sha(path)
    if not files:
        raise ValueError('Wasmtime distribution has no pinnable files')
    return {'version': distribution.version, 'module': wasmtime.__file__, 'files': files,
            'engine_configuration': 'Wasmtime Python default Store/Engine; untimed validation only'}


def wasmtime_verify(destination, iterations):
    from scripts.check_wasmtime import Guest
    guest = Guest(destination)
    records = []
    schedule = [(f, n) for f in FUNCTIONS for n in dict.fromkeys((0, 1, 12, 17, 65, iterations))]
    schedule += [(f, iterations) for _ in range(4) for f in FUNCTIONS]
    for function, count in schedule:
        argument = count if count < 2**63 else count - 2**64
        result, output = guest.call(function, [argument])
        result &= 2**64 - 1
        if (result != borrowing.expected(function, count) or output != borrowing.MARKERS.encode()
                or guest.consumed != 0):
            raise AssertionError('Wasmtime borrowing result/output/input mismatch')
        records.append({'function': function, 'iterations': count, 'value': str(result),
                        'stdout_sha256': hashlib.sha256(output).hexdigest(), 'consumed_bytes': guest.consumed})
    return records


def runner_command(dest, variant, function, iterations, warmups, timed, tools):
    directory = dest / variant
    spec = json.loads((directory / 'module.json').read_text())[function]
    if spec['params'] != ['usize'] or spec['return'] != 'u64':
        raise ValueError('Borrowing ABI drift')
    return [tools['node'], *arena.NODE_FLAGS, str(dest / 'source/borrowing_wasm_runner.mjs'),
            str(directory / 'module.wasm'), spec['symbol'], str(iterations), str(warmups), '1',
            str(int(timed)), str(borrowing.expected(function, iterations))]


def execute(dest, variant, function, iterations, warmups, timed, tools):
    command = runner_command(dest, variant, function, iterations, warmups, timed, tools)
    start = time.perf_counter_ns() if timed else None
    run = arena.command(command, check=False)
    process_ms = (time.perf_counter_ns() - start) / 1e6 if timed else None
    checked = borrowing.checked_output('direct', run, warmups, 1, timed, borrowing.expected(function, iterations))
    return {'command': command, 'process_ms': process_ms, 'returncode': run.returncode,
            'stdout_sha256': hashlib.sha256(run.stdout).hexdigest(),
            'stderr_sha256': hashlib.sha256(run.stderr).hexdigest(), **checked}


def inventory(dest):
    return {variant: {**{name: {'sha256': sha(dest / variant / name),
                              'bytes': (dest / variant / name).stat().st_size}
                         for name in ('module.wasm', 'module.json', 'module.ir.json', 'diagnostics.json')},
                      'memory_limits': arena.memory_limits((dest / variant / 'module.wasm').read_bytes())}
            for variant in VARIANTS}


def require_exercised(dest, artifacts):
    baseline = json.loads((dest / 'baseline/diagnostics.json').read_text())
    candidate = json.loads((dest / 'candidate/diagnostics.json').read_text())
    if any(row['selected'] for row in baseline['functions'].values()):
        raise AssertionError('Baseline did not disable all new local caches')
    for name in TARGETS:
        before, after = baseline['functions'][name], candidate['functions'][name]
        ids = {b['binding'] for b in after['selected'] if b['name'] == 'parcels'}
        if (len(ids) != 1 or not ids <= set(after['initialized'])
                or not ids <= set(after['readonly_for_consumed'])):
            raise AssertionError('Workload local cache was not selected, initialized and consumed: ' + name)
        if before['code_sha256'] == after['code_sha256']:
            raise AssertionError('No emitted workload function change: ' + name)
    if artifacts['baseline']['module.wasm']['sha256'] == artifacts['candidate']['module.wasm']['sha256']:
        raise AssertionError('No artifact change; refusing a no-op comparison')
    for name in ('module.json', 'module.ir.json', 'memory_limits'):
        if artifacts['baseline'][name] != artifacts['candidate'][name]:
            raise AssertionError('Public ABI, typed IR or memory limits differ: ' + name)
    if baseline['read_kernel_audit'] != candidate['read_kernel_audit']:
        raise AssertionError('Read-kernel allocation proof differs')


def tool_paths(record):
    return {name: pin['invocation'] for name, pin in record['tools'].items()}


def wasmtime_identity(python, script):
    return json.loads(arena.command([python, str(script), '_runtime']).stdout)


def assert_unchanged(dest, record):
    if state() != record['source_state']: raise AssertionError('Source/dirty drift')
    if support.pins(dest / 'source') != record['snapshot_pins']: raise AssertionError('Snapshot drift')
    tools = tool_paths(record)
    if support.tool_pins(tools) != record['tools']: raise AssertionError('Tool drift')
    if wasmtime_identity(tools['wasmtime_python'], dest / 'source/benchmark_local_slices.py') != record['wasmtime']:
        raise AssertionError('Wasmtime runtime drift')
    if inventory(dest) != record['artifacts']: raise AssertionError('Artifact drift')


def prepare(dest, iterations, wasmtime_python):
    if dest.exists(): raise ValueError('Choose a fresh nonexistent output directory')
    before = state()
    tools = {'node': shutil.which('node'), 'clang': shutil.which('clang'),
             'python': sys.executable, 'wasmtime_python': str(Path(wasmtime_python).absolute())}
    if not tools['node'] or not tools['clang']: raise ValueError('Node and Clang are required')
    pins = support.tool_pins(tools)
    source = dest / 'source'; source.mkdir(parents=True)
    for name in before['sources']:
        target = source / name; target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    script = source / 'benchmark_local_slices.py'
    runtime = wasmtime_identity(tools['wasmtime_python'], script)
    commands = []
    for variant in VARIANTS:
        command = [tools['python'], str(script), '_build', '--variant', variant,
                   '--output-dir', str(dest / variant)]
        arena.command(command); commands.append(command)
    artifacts = inventory(dest)
    require_exercised(dest, artifacts)
    checks = []
    for variant in VARIANTS:
        for function in FUNCTIONS:
            for count in dict.fromkeys((0, 1, 12, 17, 65, iterations)):
                checks.append({'variant': variant, 'function': function, 'iterations': count,
                               **execute(dest, variant, function, count, 0, False, tools)})
            checks.append({'variant': variant, 'function': function, 'iterations': iterations,
                           **execute(dest, variant, function, iterations, 3, False, tools)})
        command = [tools['wasmtime_python'], str(script), '_wasmtime', '--output-dir', str(dest / variant),
                   '--iterations', str(iterations)]
        checks.append({'variant': variant, 'runtime': 'wasmtime', 'command': command,
                       'records': json.loads(arena.command(command).stdout)})
    record = {'format': 'unified.local-slices-benchmark.v1', 'phase': 'verify',
              'source_state': before, 'snapshot_pins': support.pins(source), 'tools': pins,
              'wasmtime': runtime, 'commands': commands, 'artifacts': artifacts, 'checks': checks,
              'iterations': iterations, 'node_flags': arena.NODE_FLAGS,
              'platform': platform.platform(), 'machine': platform.machine(), 'python': sys.version,
              'comparison': 'Same compiler snapshot; baseline disables only new local selector; parameter caching retained',
              'zero_allocation_evidence': 'Closed transitive read_phase effects plus guest live/bump invariants and final live0',
              'verified_utc': datetime.now(timezone.utc).isoformat()}
    assert_unchanged(dest, record)
    write_json(dest / 'verification.json', record)
    return record


def jobs(rounds=ROUNDS, seed=SEED):
    rng, result = random.Random(seed), []
    keys = [(mode, function) for mode in ('first', 'fourth') for function in FUNCTIONS]
    starts = {key: rng.randrange(2) for key in keys}
    for round_id in range(rounds):
        groups = list(keys)
        rng.shuffle(groups)
        for mode, function in groups:
            variants = VARIANTS if (round_id + starts[mode, function]) % 2 == 0 else VARIANTS[::-1]
            result.extend((round_id, mode, function, variant) for variant in variants)
    return result


def paired_results(samples, rounds=ROUNDS):
    if len(samples) != rounds * 2 * len(FUNCTIONS) * len(VARIANTS):
        raise AssertionError('Incomplete paired schedule')
    result = []
    for mode in ('first', 'fourth'):
        for function in FUNCTIONS:
            pairs = {}
            for row in samples:
                if (row['mode'], row['function']) != (mode, function): continue
                key = (row['round'], row['variant'])
                if key in pairs: raise AssertionError('Duplicate paired sample')
                calls = [item for item in row['records'] if item['timed']]
                if len(calls) != 1: raise AssertionError('Expected exactly one timed call')
                pairs[key] = calls[0]['guest_ms']
            if set(pairs) != {(r, v) for r in range(rounds) for v in VARIANTS}:
                raise AssertionError('Missing paired sample')
            raw = [{'round': r, 'baseline_ms': pairs[r, 'baseline'], 'candidate_ms': pairs[r, 'candidate'],
                    'delta_ms': pairs[r, 'candidate'] - pairs[r, 'baseline'],
                    'ratio': pairs[r, 'candidate'] / pairs[r, 'baseline'] if pairs[r, 'baseline'] else None}
                   for r in range(rounds)]
            ratios = [p['ratio'] for p in raw]
            result.append({'mode': mode, 'function': function, 'pairs': raw,
                'baseline_ms': arena.stats([p['baseline_ms'] for p in raw]),
                'candidate_ms': arena.stats([p['candidate_ms'] for p in raw]),
                'delta_ms': arena.stats([p['delta_ms'] for p in raw]),
                'ratio': arena.stats(ratios) if all(v is not None for v in ratios) else None})
    return result


def measure(dest, iterations, quiet_window):
    record = json.loads((dest / 'verification.json').read_text())
    if not quiet_window or not quiet_window.strip(): raise ValueError('Fresh owner quiet-window clearance is required')
    if state()['dirty'] or record['source_state']['dirty']: raise ValueError('Require a clean committed verification freeze')
    if iterations != record['iterations']: raise ValueError('Iteration count differs from verification')
    if (dest / 'raw.json').exists(): raise ValueError('Measurement already exists')
    if not sys.platform.startswith('linux') or not hasattr(os, 'wait4'): raise ValueError('Mandatory RSS requires Linux wait4')
    assert_unchanged(dest, record)
    collector = support.prepare_rss(dest)
    tools, samples = tool_paths(record), []
    host = {'before_timing': borrowing.host_snapshot()}
    for round_id, mode, function, variant in jobs():
        samples.append({'round': round_id, 'mode': mode, 'function': function, 'variant': variant,
            **execute(dest, variant, function, iterations, 3 if mode == 'fourth' else 0, True, tools)})
        if len(samples) % 12 == 0: assert_unchanged(dest, record)
    host['after_timing'] = borrowing.host_snapshot()
    rss = []
    for variant in VARIANTS:
        for function in FUNCTIONS:
            command = runner_command(dest, variant, function, iterations, 0, False, tools)
            run = arena.run_with_peak_rss(command, cwd=ROOT, timeout=300)
            checked = borrowing.checked_output('direct', run, 0, 1, False, borrowing.expected(function, iterations))
            if type(run.peak_rss_kib) is not int or run.peak_rss_kib < 0: raise ValueError('Missing checked RSS')
            rss.append({'variant': variant, 'function': function, 'command': command,
                        'peak_rss_kib': run.peak_rss_kib, 'returncode': run.returncode,
                        'stdout_sha256': hashlib.sha256(run.stdout).hexdigest(),
                        'stderr_sha256': hashlib.sha256(run.stderr).hexdigest(), **checked})
    support.check_rss_collector(collector)
    assert_unchanged(dest, record)
    record.update(phase='measure', rounds=ROUNDS, seed=SEED, samples=samples,
                  paired_results=paired_results(samples), rss=rss, host_conditions=host,
                  quiet_window_clearance=quiet_window,
                  rss_method={'method': arena.RSS_METHOD, 'collector': collector,
                              'separate_untimed_first_calls': True, 'scope': 'Node whole process, not live heap'},
                  finished_utc=datetime.now(timezone.utc).isoformat())
    write_json(dest / 'raw.json', record)
    rows = ['# Direct local slice comparison', '',
            'Full export calls, including construction/reads/checks/cleanup/markers. Negative deltas favor candidate.', '',
            '| Call | Function | Baseline median ms | Candidate median ms | Paired delta median [min, max] ms |',
            '| --- | --- | ---: | ---: | ---: |']
    for p in record['paired_results']:
        delta = p['delta_ms']
        rows.append(f"| {p['mode']} | {p['function']} | {p['baseline_ms']['median']:.4f} | {p['candidate_ms']['median']:.4f} | {delta['median']:.4f} [{delta['min']:.4f}, {delta['max']:.4f}] |")
    rows += ['', '| Variant/function | Separate first-call process peak RSS KiB |', '| --- | ---: |']
    rows += [f"| {r['variant']}/{r['function']} | {r['peak_rss_kib']} |" for r in rss]
    rows += ['', '| Variant | Module bytes | Initial/maximum Wasm pages |', '| --- | ---: | --- |']
    rows += [f"| {v} | {record['artifacts'][v]['module.wasm']['bytes']} | {record['artifacts'][v]['memory_limits']} |"
             for v in VARIANTS]
    rows += ['', 'Nine seeded adjacent compiler pairs per group. Ranges are observations, not confidence intervals.',
             'Control is raw and never subtracted. First/fourth are fresh processes/instances with zero/three checked warmups.',
             'Compile/instantiate and process times remain separate raw fields. Wasmtime is untimed validation only.',
             'Static diagnostics are not dynamic counts or causal evidence. Separate first-call RSS is whole-process.', '']
    (dest / 'report.md').write_text('\n'.join(rows))
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('verify', 'measure', '_build', '_runtime', '_wasmtime'))
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--iterations', type=int, default=10000)
    parser.add_argument('--variant', choices=VARIANTS)
    parser.add_argument('--wasmtime-python', type=Path)
    parser.add_argument('--quiet-window', help='Fresh owner clearance and its UTC date/time, recorded verbatim')
    args = parser.parse_args(argv)
    if args.phase == '_runtime': print(json.dumps(runtime_identity())); return
    if args.output_dir is None: parser.error('--output-dir is required')
    dest = args.output_dir.resolve()
    if args.phase == '_build':
        if args.variant is None: parser.error('--variant is required')
        build_variant(dest, args.variant); return
    if args.phase == '_wasmtime': print(json.dumps(wasmtime_verify(dest, args.iterations))); return
    if not 10000 <= args.iterations < 2**64: parser.error('Require unsigned64 >=10000 iterations')
    if args.phase == 'verify':
        if args.wasmtime_python is None: parser.error('--wasmtime-python is required for verification')
        prepare(dest, args.iterations, args.wasmtime_python)
        print('Local slice comparison verified without clocks; no measurements collected')
    else:
        measure(dest, args.iterations, args.quiet_window)


if __name__ == '__main__':
    main()

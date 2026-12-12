"""Profile direct Wasm without editing compiler sources or timing the benchmark.

Use --source-root for a pinned checkout/source snapshot and a new --output directory.
Each instrumented body is reconstructed from verified original instruction bytes.
Requires llvm-objdump and Node with the requested V8 tier/trace switches.
"""
import argparse
import csv
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


HERE = Path(__file__).resolve().parents[2]
MODES = {'liftoff': '--liftoff-only', 'turbofan': '--no-liftoff'}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n')


def command(args):
    return subprocess.run(args, check=True, text=True, capture_output=True)


def disassemble(path):
    bodies = []
    for line in command(['llvm-objdump', '-d', path]).stdout.splitlines():
        if re.fullmatch(r'[0-9a-f]+ <(?!CODE>)[^>]*>:', line):
            bodies.append([])
        elif bodies and re.match(r'^\s*[0-9a-f]+:', line):
            encoding, mnemonic, *args = line.strip().split('\t')
            raw = bytes.fromhex(encoding.split(':')[1])
            bodies[-1].append((raw, mnemonic, args[0] if args else ''))
    return bodies


def names_for(backend):
    names = {i: 'env.' + name for name, i in backend.io_imports.items()}
    for prefix, mapping in [('fn', backend.functions), ('print', backend.printers),
                            ('numeric', backend.helpers), ('equal', backend.equalities)]:
        for key, index in mapping.items():
            label = ' '.join(map(str, key)) if isinstance(key, tuple) else str(key)
            names[index] = prefix + ':' + label
    if backend.allocator:
        names[backend.allocator.allocate] = 'heap:allocate'
        names[backend.allocator.release] = 'heap:release'
    if hasattr(backend, 'read_all'):
        names[backend.read_all] = 'io:read_all'
    for name, (kind, index) in backend.module._exports.items():
        if kind == 0:
            names.setdefault(index, 'export:' + name)
    return names


def reachable(roots, rows):
    pending, visited = list(roots), set()
    while pending:
        index = pending.pop()
        if index not in visited:
            visited.add(index)
            pending.extend(rows[index]['callees'])
    return visited


def inspect_module(backend, directory, recorded, wasm):
    module = backend.module
    names = names_for(backend)
    if set(names) != set(range(len(module._functions))):
        raise ValueError('Missing labels for generated functions')
    roots = [index for kind, index in module._exports.values() if kind == 0]
    rows = {i: {'name': name, 'callees': []} for i, name in sorted(names.items())}
    disassembly = disassemble(directory / 'original.wasm')
    sites = {}
    for (index, (locals_, original)), ops in zip(sorted(recorded.items()), disassembly, strict=True):
        if b''.join(raw for raw, _, _ in ops) != original + wasm.OP['end']:
            raise ValueError(f'disassembled bytes differ for {names[index]}')
        params, result = module._signatures[module._functions[index]]
        code = bytearray()
        sites_for_fn = []
        needs_scratch = False
        offset = 0
        for raw, op, arg in ops[:-1]:  # define_function appends the final end.
            if op in {'call', 'memory.copy', 'memory.fill'}:
                key = f'profile.{index}.{offset}'
                site = {'function': index, 'offset': offset, 'operation': op, 'key': key}
                if op == 'call':
                    site['target'] = int(arg)
                    rows[index]['callees'].append(int(arg))
                else:
                    needs_scratch = True
                    scratch = len(params) + len(locals_)
                    byte_count = module.declare_global('i64', 0, export=key + '.bytes')
                    code += wasm.local_tee(scratch) + wasm.global_get(byte_count)
                    code += wasm.local_get(scratch) + wasm.OP['i64.extend_i32_u'] + wasm.OP['i64.add']
                    code += wasm.global_set(byte_count)
                counter = module.declare_global('i64', 0, export=key)
                code += wasm.global_get(counter) + wasm.const(1, 'i64') + wasm.OP['i64.add'] + wasm.global_set(counter)
                sites_for_fn.append(site)
                sites[key] = site
            elif op.startswith(('call_', 'return_call', 'ref.func')):
                raise ValueError(f'Call graph requires support for {op}')
            code += raw
            offset += len(raw)
        body_bytes = len(module._bodies.pop(index))
        rows[index].update(params=params, result=result, local_types=dict(Counter(locals_)), locals=len(locals_),
                           instruction_bytes=len(original), body_bytes=body_bytes, sites=sites_for_fn)
        wasm.Module.define_function(module, index, locals_ + (('i32',) if needs_scratch else ()), bytes(code))
    live = reachable(roots, rows)
    for index, row in rows.items():
        row['reachable'] = index in live
    (directory / 'counted.wasm').write_bytes(module.encode())
    write_json(directory / 'functions.json', rows)
    return sites


def run_guest(directory, root, module, case, flags=(), profile=None):
    cmd = ['node', *flags, HERE / 'tools/profiling/profile_error_results.mjs', directory / module,
           directory / (case.name + '.bin'), directory / (case.name + '.json'),
           (root / 'runtime/js/wasm-runtime.mjs').as_uri()]
    if profile:
        cmd.append(profile)
    result = command(cmd)
    lines = result.stdout.splitlines()
    return json.loads(lines[-1]), '\n'.join(lines[:-1]) + '\n' + result.stderr


def sample_summary(profile):
    nodes = {node['id']: node['callFrame'] for node in profile['nodes']}
    leaves = Counter()
    for node in profile['samples']:
        frame = nodes[node]
        leaves[frame['functionName'] or frame['url'] or '(anonymous)'] += 1
    return dict(leaves.most_common())


def write_summary(directory):
    """Join original-byte static and tier traces with single-large-input counters."""
    functions = json.loads((directory / 'functions.json').read_text())
    counts = json.loads((directory / 'large-counts.json').read_text())
    entries = Counter()
    for row in functions.values():
        for site in row.get('sites', ()):
            if site['operation'] == 'call':
                entries[site['target']] += counts[site['key']]
    defined = {int(i) for i, row in functions.items() if 'body_bytes' in row}
    tiers = {}
    pattern = r'#(\d+) using (\w+), took ([.\d]+) ms .*?bodysize (\d+) codesize (\d+)'
    for mode in MODES:
        trace = (directory / (mode + '-compilation.log')).read_text()
        events = re.findall(pattern, trace)
        if len(events) != len(defined) or {int(event[0]) for event in events} != defined:
            raise ValueError(f'Missing or duplicate eager compilation trace for {mode}')
        leaves = json.loads((directory / (mode + '-leaves.json')).read_text())
        by_index = {}
        for index, compiler, ms, body_size, code_size in events:
            if compiler.lower() != mode or int(body_size) != functions[index]['body_bytes']:
                raise ValueError(f'Trace/compiler mismatch at {index}')
            by_index[index] = {
                mode + '_trace_ms': float(ms), mode + '_code_bytes': int(code_size),
                mode + '_leaf_samples': leaves.get(f'wasm-function[{index}]', 0),
            }
        tiers[mode] = by_index
    rows = []
    for index, fn in functions.items():
        row = dict(index=index, name=fn['name'], reachable=fn['reachable'],
                   body_bytes=fn.get('body_bytes'), instruction_bytes=fn.get('instruction_bytes'),
                   locals=fn.get('locals'), guest_calls_received=entries[int(index)])
        for operation in ('memory.copy', 'memory.fill'):
            keys = [s['key'] for s in fn.get('sites', ()) if s['operation'] == operation]
            row[operation + '_sites'] = len(keys)
            row[operation + '_count'] = sum(counts[k] for k in keys)
            row[operation + '_bytes'] = sum(counts[k + '.bytes'] for k in keys)
        for tier in tiers.values():
            row.update(tier.get(index, {}))
        rows.append(row)
    with (directory / 'functions.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=next(row.keys() for row in rows if row['body_bytes']))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, default=HERE)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--match-archive', type=Path, help='require identical bytes to <dir>/<workload>/direct-wasm/module.wasm')
    args = parser.parse_args()
    root = args.source_root.resolve()
    sys.path.insert(0, str(root))
    from tools.bench import benchmark_programs as programs
    from crank_lang.backends.direct_wasm import wasm_binary as wasm
    from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend

    class RecordingModule(wasm.Module):
        def define_function(self, index, locals_, code):
            recorded[index] = (tuple(locals_), code)
            super().define_function(index, locals_, code)

    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    options = command(['node', '--v8-options']).stdout
    for flag in ('--liftoff-only', '--liftoff', '--wasm-lazy-compilation', '--trace-wasm-compilation-times'):
        if flag + ' (' not in options:
            raise RuntimeError(f'Node does not advertise {flag}')
    write_json(out / 'environment.json', {
        'node': json.loads(command(['node', '-p', 'JSON.stringify(process.versions)']).stdout),
        'llvm': command(['llvm-objdump', '--version']).stdout.splitlines()[0],
        'modes': MODES, 'common_flags': ['--no-wasm-lazy-compilation', '--trace-wasm-compilation-times'],
        'sample_interval_us': 200, 'sample_runs': 8,
        'sources': {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest() for rel in
                    ('crank_lang/backends/direct_wasm/direct_wasm.py', 'crank_lang/backends/direct_wasm/direct_wasm_memory.py', 'crank_lang/backends/direct_wasm/direct_wasm_io.py', 'crank_lang/backends/direct_wasm/wasm_binary.py',
                     'tools/bench/benchmark_programs.py', 'examples/expression-evaluator.crk', 'examples/packet-report.crk')},
    })
    for name, cases in [('expressions', programs.expressions()), ('packets', programs.packets())]:
        directory = out / name
        directory.mkdir()
        backend = DirectWasmBackend(programs.frontend(root / 'examples' / (programs.SOURCES[name] + '.crk')))
        recorded = {}
        backend.module = RecordingModule()
        binary, _ = backend.generate()
        if args.match_archive:
            reference = args.match_archive / name / 'direct-wasm/module.wasm'
            if reference.read_bytes() != binary:
                raise ValueError(f'Compiler output differs from {reference}')
        (directory / 'original.wasm').write_bytes(binary)
        sites = inspect_module(backend, directory, recorded, wasm)
        for case in cases:
            (directory / (case.name + '.bin')).write_bytes(case.data)
            write_json(directory / (case.name + '.json'), case.metadata())
            run_guest(directory, root, 'original.wasm', case)
            counted, _ = run_guest(directory, root, 'counted.wasm', case)
            write_json(directory / (case.name + '-counts.json'), counted['counters'])
            if not sites.keys() <= counted['counters'].keys():
                raise ValueError('Missing counters')
            if case.name == 'large':
                for mode, flag in MODES.items():
                    profile = directory / (mode + '.cpuprofile')
                    _, trace = run_guest(directory, root, 'original.wasm', case, [
                        '--no-wasm-lazy-compilation', flag, '--trace-wasm-compilation-times'], profile)
                    (directory / (mode + '-compilation.log')).write_text(trace)
                    write_json(directory / (mode + '-leaves.json'), sample_summary(json.loads(profile.read_text())))
        write_summary(directory)
        print(name, len(binary), 'bytes', hashlib.sha256(binary).hexdigest(), flush=True)


if __name__ == '__main__':
    main()

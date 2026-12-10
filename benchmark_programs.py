"""Validate the two command-line workloads, then benchmark their frozen binaries."""
import argparse
import base64
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import sys
import time

from direct_wasm import DirectWasmBackend, build as build_direct
from ir import lower
from modules import compile_path


ROOT = Path(__file__).resolve().parent
SOURCES = {'expressions': 'expression-evaluator', 'packets': 'packet-report'}
WASM = ('clang-wasm', 'direct-wasm')
NATIVE = ('unified-release', 'c', 'rust', 'go')
SIZES = ('small', 'medium', 'large')
SEED = 173205
NODE_FLAGS = ['--no-wasm-lazy-compilation']


@dataclass(frozen=True)
class Case:
    name: str
    data: bytes
    stdout: bytes
    status: int = 0

    def metadata(self):
        return {'bytes': len(self.data), 'sha256': digest(self.data),
                'expected_stdout': self.stdout.decode('ascii'), 'expected_status': self.status}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def expressions():
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (32, 2048, 32768))):
        rng = random.Random(SEED + i)
        lines, total = [], 0
        for line in range(count):
            a, b, c, d = (rng.randrange(1, 100) for _ in range(4))
            # The expected value comes from the chosen tree; no port or eval
            # parses the rendered expression to establish its expected output.
            forms = [(f'{a}-{b}*{c}+{d}', a - b*c + d),
                     (f'-({a}+{b}) * ({c}-{d})', -(a+b)*(c-d)),
                     (f'({a}*{b}-{c})- -{d}', a*b-c+d),
                     (f'--{a}\t+ {b} * -({c}+{d})', a-b*(c+d))]
            expr, value = forms[line % len(forms)]
            lines.append(expr)
            total += value
            assert -(2**31) <= total < 2**31
        wire = '\r\n'.join(lines).encode('ascii')
        cases.append(Case(name, wire, f'{count} {total}\n'.encode()))
    cases.extend([Case('empty', b'\r\n\t   \n', b'0 0\n'),
                  Case('minimum', b'-2147483647-1', b'1 -2147483648\n')])
    for name, wire in {
        'missing-close': b'1+2\n(4*5', 'missing-operand': b'4+',
        'non-ascii': b'1\n\xff', 'literal-overflow': b'-2147483648',
        'add-overflow': b'2147483647+1-1', 'mul-overflow': b'46341*46341',
        'unary-overflow': b'-(-2147483647-1)', 'sum-overflow': b'2147483647\n1',
        'depth': b'(' * 33 + b'1' + b')' * 33, 'input-limit': b' ' * (2**20 + 1),
    }.items():
        cases.append(Case(name, wire, b'error\n', 1))
    return cases


def packet_case(name, frames):
    wire = bytearray()
    counts = Counter()
    payload_bytes = 0
    for tag, payload in frames:
        counts[tag] += 1
        payload_bytes += len(payload)
        header = bytes([tag]) + len(payload).to_bytes(2, 'little')
        wire.extend(header + payload + bytes([(sum(header) + sum(payload)) % 256]))
    checksum = 1
    for byte in wire:
        checksum = (checksum * 257 + byte) % 65521
    output = (f'frames {sum(counts.values())} bytes {payload_bytes} tags '
              f'{counts[1]} {counts[2]} {counts[3]} digest {checksum}\n').encode()
    return Case(name, bytes(wire), output)


def packets():
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (12, 512, 8192))):
        rng = random.Random(SEED + i)
        frames = [(rng.randint(1, 3), rng.randbytes(rng.randrange(257))) for _ in range(count)]
        cases.append(packet_case(name, frames))
    cases.extend([packet_case('empty', []), packet_case('zero-length', [(3, b'')]),
                  packet_case('max-length', [(2, bytes(range(255)) * 257)])])
    prefix = cases[0].data
    for name, suffix, message in [
        ('short-header', b'\x00\x00', 'truncated frame'),
        ('unknown-tag', b'\x00\xff\xff', 'invalid tag'),
        ('partial-payload', b'\x01\x02\x00x', 'truncated frame'),
        ('missing-checksum', b'\x02\x00\x00', 'truncated frame'),
        ('bad-checksum', b'\x03\x01\x00\xff\x00', 'checksum mismatch'),
    ]:
        cases.append(Case(name, prefix + suffix, (message + '\n').encode(), 1))
    return cases


def command(args, *, data=None, env=None, check=True, timeout=120):
    result = subprocess.run(args, cwd=ROOT, env=env, input=data, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f'{args} exited {result.returncode}: {result.stderr.decode(errors="replace")}')
    return result


def frontend(source):
    _, checker, diagnostics, _ = compile_path(source)
    if diagnostics:
        raise ValueError([d.message for d in diagnostics])
    return lower(checker)


def build_commands(workload, dest, tools):
    source = ROOT / 'examples' / (SOURCES[workload] + '.uni')
    port = ROOT / 'benchmarks/programs' / workload
    uni = [sys.executable, str(ROOT / 'uni.py'), 'build', str(source)]
    commands = {
        'unified-debug': [*uni, '--target', 'native'],
        'unified-release': [*uni, '--target', 'native', '--release'],
        'clang-wasm': [*uni, '--target', 'wasm', '--release'],
        'direct-wasm': [*uni, '--target', 'wasm', '--wasm-backend', 'direct'],
    }
    for key in commands:
        commands[key] += ['-o', str(dest / key)]
    commands['c'] = [tools['clang'], '-std=c11', '-O2', '-g', '-Wall', '-Wextra',
                     str(port / 'main.c'), '-o', str(dest / 'c/program')]
    commands['rust'] = [tools['rustc'], '--edition=2021', '-C', 'opt-level=2', '-C',
                        'overflow-checks=yes', str(port / 'main.rs'), '-o', str(dest / 'rust/program')]
    commands['go'] = [tools['go'], 'build', '-trimpath', '-o', str(dest / 'go/program'), str(port / 'main.go')]
    if tools['zig']:
        libc = ['-lc'] if workload == 'expressions' else []
        commands['zig'] = [tools['zig'], 'build-exe', '-O', 'ReleaseSafe', *libc,
                           str(port / 'main.zig'), '-femit-bin=' + str(dest / 'zig/program')]
    return commands


def artifact(dest, key):
    return dest / key / ('module.wasm' if key in WASM else 'program')


def artifact_inventory(dest, commands):
    return {key: {'bytes': artifact(dest, key).stat().st_size,
                  'sha256': digest(artifact(dest, key).read_bytes())} for key in commands}


def check_outcome(case, status, stdout, key):
    if (status, stdout) != (case.status, case.stdout):
        raise ValueError(f'{key}/{case.name}: expected ({case.status}, {case.stdout!r}), '
                         f'got ({status}, {stdout[:400]!r})')


def execute(dest, key, case, tools):
    path = artifact(dest, key)
    is_wasm = key in WASM
    args = ([tools['node'], *NODE_FLAGS, ROOT / 'benchmark_programs_wasm.mjs', path]
            if is_wasm else [path])
    start = time.perf_counter_ns()
    run = command(args, data=case.data, check=False, timeout=30)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    times = {'process_ms': elapsed}
    if is_wasm:
        if run.returncode:
            raise RuntimeError(f'{key}/{case.name} driver error: {run.stderr.decode(errors="replace")}')
        metrics = json.loads(run.stdout)
        status = metrics.pop('status')
        stdout = base64.b64decode(metrics.pop('stdout_base64'), validate=True)
        if metrics.pop('consumed_bytes') != len(case.data):
            raise ValueError(f'{key}/{case.name}: input not fully read')
        times.update(metrics)
    else:
        status, stdout = run.returncode, run.stdout
    check_outcome(case, status, stdout, key)
    return {'status': status, 'stdout': stdout.decode('ascii')}, times


def summarize(values):
    return {'median_ms': statistics.median(values), 'samples_ms': values}


def measure(action, samples):
    values = []
    for _ in range(samples):
        start = time.perf_counter_ns()
        action()
        values.append((time.perf_counter_ns() - start) / 1e6)
    return summarize(values)


def runtimes(dest, cases, tools, samples):
    runners = (*NATIVE, *(('zig',) if tools['zig'] else ()), *WASM)
    jobs = [(key, case) for case in cases if case.name in SIZES for key in runners]
    records = {case.name: {key: {} for key in runners} for case in cases if case.name in SIZES}
    rng = random.Random(SEED)
    for _ in range(samples):
        rng.shuffle(jobs)
        for key, case in jobs:
            _, metrics = execute(dest, key, case, tools)
            for name, value in metrics.items():
                records[case.name][key].setdefault(name, []).append(value)
    return {size: {key: {metric: summarize(v) for metric, v in metrics.items()}
                   for key, metrics in runners.items()} for size, runners in records.items()}


def build_times(workload, dest, tools, env, samples):
    source = ROOT / 'examples' / (SOURCES[workload] + '.uni')
    typed = frontend(source)
    # This tree is separate from the correctness-checked launch artifacts.
    dest.mkdir(parents=True, exist_ok=True)
    results = {
        'frontend_through_typed_ir': measure(lambda: frontend(source), samples),
        'direct_binary_and_manifest_in_memory': measure(lambda: DirectWasmBackend(typed).generate(), samples),
        'direct_artifacts_from_typed_ir': measure(lambda: build_direct(typed, dest / 'direct-wasm'), samples),
    }
    for key, args in build_commands(workload, dest, tools).items():
        if key == 'unified-debug':
            continue
        (dest / key).mkdir(parents=True, exist_ok=True)
        results[key + '_full_command'] = measure(lambda: command(args, env=env), samples)
    return results


def file_hashes(paths):
    return {str(p.relative_to(ROOT)): digest(p.read_bytes()) for p in sorted(paths)}


def system_info(tools):
    versions = {k: command([v, 'version' if k in {'go', 'zig'} else '--version']).stdout.decode().strip()
                for k, v in tools.items() if v}
    cpu = platform.processor()
    cpuinfo = Path('/proc/cpuinfo')
    if cpuinfo.exists():
        cpu = next((line.split(':', 1)[1].strip() for line in cpuinfo.read_text().splitlines()
                    if line.startswith('model name')), cpu)
    return {'platform': platform.platform(), 'cpu': cpu, 'python': sys.version, 'tools': tools,
            'versions': versions, 'node_flags': NODE_FLAGS, 'zig_available': bool(tools['zig']),
            'cpu_affinity': sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else None,
            'git_head': command(['git', 'rev-parse', 'HEAD']).stdout.decode().strip()}


def write_json(path, report):
    path.write_text(json.dumps(report, indent=2) + '\n')


def run(phase, dest, samples):
    tools = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
    for k in ('clang', 'rustc', 'go', 'node'):
        if not tools[k]:
            raise RuntimeError(f'{k} is required')
    env = {**os.environ, 'GOCACHE': str(dest / 'go-cache'), 'GOTOOLCHAIN': 'local',
           'GOPROXY': 'off', 'GOWORK': 'off', 'GOFLAGS': '',
           'ZIG_GLOBAL_CACHE_DIR': str(dest / 'zig-global-cache'),
           'ZIG_LOCAL_CACHE_DIR': str(dest / 'zig-local-cache')}
    dest.mkdir(parents=True, exist_ok=True)
    inputs = {'expressions': expressions(), 'packets': packets()}
    sources = [ROOT / 'examples' / (v + '.uni') for v in SOURCES.values()]
    sources += [ROOT / 'benchmarks/programs' / k / ('main.' + ext)
                for k in SOURCES for ext in ('c', 'rs', 'go')]
    if tools['zig']:
        sources += [ROOT / 'benchmarks/programs' / k / 'main.zig' for k in SOURCES]
    sources += [ROOT / (m + '.py') for m in (
        'affine', 'backend', 'backend_access', 'backend_cleanup', 'backend_layouts', 'backend_ops',
        'backend_sequence', 'benchmark_programs', 'compiler_data', 'direct_wasm', 'direct_wasm_io', 'direct_wasm_memory',
        'enum_lowering', 'frontend', 'ir', 'liveness', 'modules', 'origins', 'ownership', 'runtime',
        'uni', 'wasm_abi', 'wasm_allocator', 'wasm_binary', 'wasm_numeric')]
    sources += list((ROOT / 'core').rglob('*.uni'))
    sources += [ROOT / f for f in ('benchmark_programs_wasm.mjs', 'wasm-runtime.mjs', 'c_runtime.h')]
    hashes = file_hashes(sources)
    datasets = {k: {c.name: c.metadata() for c in cases} for k, cases in inputs.items()}
    manifest = dest / 'validation.json'
    if phase == 'validate':
        report = {'system': system_info(tools), 'inputs': datasets, 'source_sha256': hashes,
                  'seed': SEED, 'workloads': {}, 'complete': False}
        write_json(manifest, report)
        for workload, cases in inputs.items():
            base = dest / workload
            commands = build_commands(workload, base, tools)
            for key, args in commands.items():
                (base / key).mkdir(parents=True, exist_ok=True)
                command(args, env=env)
            checks = {case.name: {key: execute(base, key, case, tools)[0] for key in commands}
                      for case in cases}
            interpreted = {}
            source = ROOT / 'examples' / (SOURCES[workload] + '.uni')
            for case in cases:
                if len(case.data) <= 2048:
                    result = command([sys.executable, ROOT / 'uni.py', 'run', source, '--steps', '200000'],
                                     data=case.data, check=False)
                    check_outcome(case, result.returncode, result.stdout, 'interpreter')
                    interpreted[case.name] = {'status': result.returncode, 'stdout': result.stdout.decode('ascii')}
            report['workloads'][workload] = {'commands': commands, 'checks': checks, 'interpreter': interpreted,
                                             'artifacts': artifact_inventory(base, commands)}
            print(f'{workload}: {len(cases)*len(commands)} compiled and {len(interpreted)} interpreter checks passed', flush=True)
        report['complete'] = True
        write_json(manifest, report)
        return
    report = json.loads(manifest.read_text())
    if not report['complete'] or report['source_sha256'] != hashes or report['inputs'] != datasets:
        raise ValueError('Inputs or sources changed; rerun validate')
    system = system_info(tools)
    if system['versions'] != report['system']['versions']:
        raise ValueError('Toolchain changed; rerun validate')
    for workload, entry in report['workloads'].items():
        current = artifact_inventory(dest / workload, entry['commands'])
        if current != entry['artifacts']:
            raise ValueError(f'{workload} artifact changed; rerun validate')
    report['measurement_system'] = system
    report['utc_start'] = datetime.now(timezone.utc).isoformat()
    report['samples'] = samples
    report['methodology'] = {
        'cache_state': 'Validation precedes measurement. OS cache uncontrolled. Go and Zig use persistent per-output build caches. No cache eviction.',
        'native': 'Fresh process per invocation; same input pipe and captured stdout/status. Includes startup, reading, computation, formatting, exit.',
        'wasm': 'Fresh Node process, module and instance. Input preloaded before compilation. Guest time includes synchronous host byte copies and formatting. No deliberate guest warmup.',
        'build': 'First two in-process stages omit output writes. Direct artifact API starts at typed IR. Full commands include process startup and normal artifact writes; native Unified produces executable and shared library. Go/Zig cache hits may reuse compiled work.',
        'order': 'Five to seven sequential, deterministically shuffled rounds per workload. Runtime samples finish before any timed build command.',
    }
    for workload, cases in inputs.items():
        report['workloads'][workload]['runtime'] = runtimes(dest / workload, cases, tools, samples)
    for workload, entry in report['workloads'].items():
        timed_dir = dest / 'build-timing' / workload
        entry['build_commands'] = {key: args for key, args in build_commands(workload, timed_dir, tools).items()
                                   if key != 'unified-debug'}
        entry['build'] = build_times(workload, timed_dir, tools, env, samples)
    report['utc_end'] = datetime.now(timezone.utc).isoformat()
    write_json(dest / 'report.json', report)
    print(dest / 'report.json', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['validate', 'measure'])
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs/program-benchmarks')
    parser.add_argument('--samples', type=int, choices=range(5, 8), default=5)
    opts = parser.parse_args()
    run(opts.phase, opts.output.resolve(), opts.samples)

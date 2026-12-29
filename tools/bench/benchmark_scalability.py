"""Compile-scaling experiment: clock-free verification, then guarded build timing.

This is synthetic arithmetic, not a tokenizer or runtime benchmark. The oracle
is computed independently in Python. Every scenario runs all requested engines.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
SIZES = {"small": 10_000, "medium": 50_000, "large": 100_000}
SEED = 0x5CA1AB1E
EDIT_SCENARIOS = ("cold", "unchanged", "leaf-body", "public-interface")
ENGINES = ("native", "direct", "clang")
# No performance API, timestamps or runtime timing in this verifier.
RUNNER = '''import {readFileSync} from 'node:fs';
import {instantiate} from './wasm-runtime.mjs';
const output = [];
const module = new WebAssembly.Module(readFileSync(process.argv[2]));
const instance = await instantiate(module, text => output.push(Buffer.from(text)), {
 read(target) { return 0; },
 write(bytes) { output.push(Buffer.from(bytes)); return 0; }
});
const status = instance.exports.uni_run();
process.stdout.write(JSON.stringify({status, stdout: Buffer.concat(output).toString()}));
'''


@dataclass(frozen=True)
class Workload:
    name: str
    requested_lines: int
    modules: int
    source: Path
    expected: int
    lines: int


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def inventory(root):
    return {str(p.relative_to(root)): sha256(p.read_bytes())
            for p in sorted(root.rglob('*')) if p.is_file()}


def write_json(path, value, *, sort_keys=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=sort_keys) + '\n')


def command(args, *, cwd=ROOT):
    result = subprocess.run([str(x) for x in args], cwd=cwd, capture_output=True, text=True)
    return {'command': [str(x) for x in args], 'status': result.returncode,
            'stdout': result.stdout, 'stderr': result.stderr}


def require_success(record):
    if record['status']:
        raise ValueError(f"command failed: {record}")


def oracle(module_count, rows, *, edited=False, interface=False):
    # Deliberately independent of parsing generated source or compiler output.
    values = [((i * 97 + j * 31 + SEED) % 1009) % 97
              for i in range(module_count) for j in range(rows)]
    if edited:
        values[0] = (((SEED % 1009) + 1) % 1009) % 97
    return sum(values) + (7 if interface else 0)


def generate_workload(destination, name='small', *, lines=None, modules=None):
    requested = SIZES[name] if lines is None else lines
    count = max(2, requested // 250) if modules is None else modules
    if requested < 1 or count < 1:
        raise ValueError('lines and modules must be positive')
    rows = max(1, (requested - 12 - count * 8) // (count * 3))
    source = destination / 'bench'
    source.mkdir(parents=True, exist_ok=True)
    (source / 'generic.crk').write_text('module bench.generic\nexport fn identity(comptime T: Type, value: T) -> T { return value }\n')
    for i in range(count):
        body = [f'module bench.worker{i}', 'import generic.{identity}', '',
                f'export fn score_{i}() -> i32 {{', '    mut total: i32 = 0']
        for j in range(rows):
            value = (i * 97 + j * 31 + SEED) % 1009
            body += [f'    // synthetic arithmetic row {j}',
                     f'    let token_{j}: i32 = identity(i32, {value})',
                     f'    total += token_{j} % 97']
        body += ['    return total', '}', '']
        (source / f'worker{i}.crk').write_text('\n'.join(body))
    main = ['module bench.main', *[f'import worker{i}.{{score_{i}}}' for i in range(count)],
            '', 'fn main() {', '    mut total: i32 = 0',
            *[f'    total += score_{i}()' for i in range(count)], '    print(total)', '}', '']
    (source / 'main.crk').write_text('\n'.join(main))
    actual = sum(p.read_text().count('\n') for p in source.glob('*.crk'))
    return Workload(name, requested, count, source / 'main.crk', oracle(count, rows), actual)


def expected_output(workload):
    return f'{workload.expected}\n'


def mutate(root, scenario):
    if scenario == 'leaf-body':
        path = root / 'bench/worker0.crk'
        text = path.read_text()
        old = f'identity(i32, {SEED % 1009})'
        assert text.count(old) >= 1
        path.write_text(text.replace(old, f'identity(i32, {(SEED % 1009 + 1) % 1009})', 1))
    elif scenario == 'public-interface':
        path = root / 'bench/worker0.crk'
        text = path.read_text()
        assert 'score_0() -> i32' in text
        path.write_text(text.replace('score_0() -> i32', 'score_0(extra: i32) -> i32').replace('return total', 'return total + extra'))
        path = root / 'bench/main.crk'
        path.write_text(path.read_text().replace('score_0()', 'score_0(7)'))


def pins():
    tracked = command(['git', 'ls-files', '-z'])
    require_success(tracked)
    names = set(tracked['stdout'].split('\0')) | {'tools/bench/benchmark_scalability.py'}
    files = {name: sha256((ROOT / name).read_bytes()) for name in sorted(names)
             if name and (ROOT / name).is_file() and not name.startswith('outputs/')}
    tools = {}
    for name in ('clang', 'node', 'ld', 'ld.lld', 'wasm-ld', 'python'):
        path = sys.executable if name == 'python' else shutil.which(name)
        if path:
            resolved = Path(path).resolve()
            tools[name] = {'path': path, 'resolved': str(resolved), 'sha256': sha256(resolved.read_bytes()),
                           'version': command([path, '--version'])}
    revision = command(['git', 'rev-parse', 'HEAD'])
    require_success(revision)
    return {'commit': revision['stdout'].strip(), 'sources': files, 'tools': tools, 'platform': platform.platform(), 'python': sys.version,
            'environment': {key: value for key, value in sorted(os.environ.items())
                            if key in {'PATH', 'CPATH', 'C_INCLUDE_PATH', 'LIBRARY_PATH', 'LD_LIBRARY_PATH',
                                       'COMPILER_PATH', 'GCC_EXEC_PREFIX', 'SDKROOT', 'LANG', 'LC_ALL',
                                       'SOURCE_DATE_EPOCH', 'MACOSX_DEPLOYMENT_TARGET', 'CPLUS_INCLUDE_PATH',
                                       'OBJC_INCLUDE_PATH', 'UNI_COMPILER_PROFILE', 'UNI_NATIVE_JOBS'}}}


def driver_pins(driver):
    """Retain the driver basename alongside the tracked source inventory."""
    result = pins()
    path = Path(driver)
    result['sources'][path.name] = sha256(path.read_bytes())
    return result


def checkout_status():
    return subprocess.run(['git', 'status', '--porcelain=v1'], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout


def run_artifact(engine, out):
    if engine == 'native':
        result = command([out / PROGRAM])
        return {'status': result['status'], 'stdout': result['stdout'], 'stderr': result['stderr']}
    # Keep the runner adjacent to its imports; verification never reads a clock.
    result = command([shutil.which('node'), out.parent.parent / 'runner/verify.mjs', out / 'module.wasm'])
    if result['status']:
        return {'status': result['status'], 'stdout': result['stdout'],
                'stderr': result['stderr'], 'runner': result}
    try:
        execution = json.loads(result['stdout'])
        if not isinstance(execution, dict) or not {'status', 'stdout'} <= execution.keys():
            raise ValueError('runner did not return status and stdout')
    except (ValueError, TypeError) as exc:
        return {'status': 1, 'stdout': result['stdout'], 'stderr': result['stderr'],
                'runner': result, 'error': str(exc)}
    return {**execution, 'runner': result}


def sequence(root, evidence, config, *, timed=False, reference=None):
    if (root / 'bench').exists():
        shutil.rmtree(root / 'bench')
    if (root / 'artifacts').exists():
        shutil.rmtree(root / 'artifacts')
    workload = generate_workload(root, config['name'], lines=config['requested_lines'], modules=config['modules'])
    rows = sum('let token_' in line for line in (root / 'bench/worker0.crk').read_text().splitlines())
    runner = root / 'runner'
    runner.mkdir(exist_ok=True)
    (runner / 'verify.mjs').write_text(RUNNER)
    shutil.copyfile(ROOT / 'runtime/js/wasm-runtime.mjs', runner / 'wasm-runtime.mjs')
    # The runtime may import sibling adapters. Preserve those imports as-is.
    for path in ROOT.glob('runtime/js/*.mjs'):
        if path.name != 'verify.mjs':
            shutil.copyfile(path, runner / path.name)
    result = {}
    for scenario in EDIT_SCENARIOS:
        mutate(root, scenario)
        snapshot = evidence / scenario
        snapshot.mkdir(parents=True, exist_ok=False)
        before = inventory(root / 'bench')
        shutil.copytree(root / 'bench', snapshot / 'sources')
        if inventory(snapshot / 'sources') != before:
            raise ValueError('generated source drift while snapshotting')
        expected = f"{oracle(workload.modules, rows, edited=scenario in ('leaf-body', 'public-interface'), interface=scenario == 'public-interface')}\n"
        entry = {'sources': before, 'expected': expected, 'engines': {}}
        if reference is not None:
            original = reference['scenarios'][scenario]
            if before != original['sources'] or expected != original['expected']:
                raise ValueError('scenario differs from verified sources/oracle')
        write_json(snapshot / 'result.json', entry)
        for engine in ENGINES:
            out = root / 'artifacts' / engine
            args = [sys.executable, ROOT / 'crank', 'build', workload.source, '-o', out]
            args += ['--target', 'native', '--native-artifact', 'exe'] if engine == 'native' else ['--target', 'wasm', '--wasm-backend', engine]
            started = time.perf_counter_ns() if timed else None
            build = command(args)
            elapsed = time.perf_counter_ns() - started if timed else None
            # Retain diagnostic failures and partial artifacts before raising.
            engine_record = {'build': build}
            if timed:
                engine_record['build_ns'] = elapsed
            entry['engines'][engine] = engine_record
            if out.exists():
                shutil.copytree(out, snapshot / engine)
                engine_record['artifacts'] = inventory(out)
            write_json(snapshot / 'result.json', entry)
            require_success(build)
            if reference is not None:
                artifact = PROGRAM if engine == 'native' else 'module.wasm'
                if engine_record['artifacts'][artifact] != original['engines'][engine]['artifacts'][artifact]:
                    raise ValueError(f'{scenario}/{engine}: executable differs from verified artifact')
            execution = run_artifact(engine, out)
            engine_record['execution'] = execution
            if inventory(out) != engine_record['artifacts']:
                raise ValueError('artifact drift during execution')
            write_json(snapshot / 'result.json', entry)
            if execution['status'] != 0 or execution['stdout'] != expected:
                raise ValueError(f'{scenario}/{engine}: wrong execution: {execution}, expected {expected!r}')
            if engine == 'native':
                receipt = json.loads((out / '.native-cache/build.json').read_text())
                engine_record['cache_receipt'] = receipt
                reused = [unit['reused'] for unit in receipt['units']]
                if scenario == 'cold' and any(reused):
                    raise ValueError('cold build unexpectedly reused native objects')
                if scenario == 'unchanged' and not all(reused):
                    raise ValueError('unchanged build did not reuse native objects')
        if inventory(root / 'bench') != before:
            raise ValueError('generated source drift during build')
        write_json(snapshot / 'result.json', entry)
        result[scenario] = entry
    return {'requested_lines': workload.requested_lines, 'actual_lines': workload.lines,
            'modules': workload.modules, 'scenarios': result}


KERNEL_INPUT = b"alpha 12 beta 34"


def verify_kernel(root):
    """Small realistic owner/scan control, deliberately outside scaling timings."""
    root.mkdir()
    source = root / 'scan.crk'
    data = ','.join(str(byte) for byte in KERNEL_INPUT)
    source.write_text('''import "base:mem"
type Token { kind: u8, text: Buffer(u8) }
fn scan(input: []u8) -> mem.Error!Buffer(Token) {
    mut heap = system_allocator()
    mut tokens = try buffer.reserve(Token, mut heap, 8)
    mut index: usize = 0
    while index < input.len {
        if input[index] == 32 { index += 1 continue }
        let start = index
        while index < input.len and input[index] != 32 { index += 1 }
        mut text = try buffer(u8, mut heap, index - start)
        mut offset: usize = 0
        while offset < text.len { text[offset] = input[start + offset] offset += 1 }
        mut kind: u8 = 1
        if input[start] >= 48 and input[start] <= 57 { kind = 2 }
        try buffer.push(mut tokens, Token {kind:kind,text:move text})
    }
    return move tokens
}
fn main() -> mem.Error!void {
    let input = [''' + str(len(KERNEL_INPUT)) + ']u8 {' + data + '''}
    let tokens = try scan(input)
    mut digest: i32 = 0
    for token in view(tokens) {
        digest += token.kind as i32 * 100
        for byte in view(token.text) { digest += byte as i32 }
    }
    print(digest)
    return
}
''')
    expected = str(sum((2 if token.isdigit() else 1) * 100 + sum(token)
                       for token in KERNEL_INPUT.split())) + '\n'
    runner = root / 'runner'
    runner.mkdir()
    (runner / 'verify.mjs').write_text(RUNNER)
    for path in ROOT.glob('runtime/js/*.mjs'):
        shutil.copyfile(path, runner / path.name)
    records = {'label': 'owning token scanner correctness control; untimed', 'expected': expected, 'engines': {}}
    write_json(root / 'result.json', records)
    for engine in ENGINES:
        out = root / 'artifacts' / engine
        args = [sys.executable, ROOT / 'crank', 'build', source, '-o', out]
        args += ['--target', 'native', '--native-artifact', 'exe'] if engine == 'native' else ['--target', 'wasm', '--wasm-backend', engine]
        build = command(args)
        records['engines'][engine] = {'build': build}
        write_json(root / 'result.json', records)
        require_success(build)
        artifacts = inventory(out)
        execution = run_artifact(engine, out)
        if inventory(out) != artifacts:
            raise ValueError('kernel artifact drift during execution')
        records['engines'][engine].update(execution=execution, artifacts=artifacts)
        write_json(root / 'result.json', records)
        if execution['status'] != 0 or execution['stdout'] != expected:
            raise ValueError(f'owning token scanner mismatch: {execution}')
    return records


def verify(destination, *, sizes=('small', 'medium', 'large'), lines=None, modules=None):
    destination = destination.resolve()
    fresh = not destination.exists() or (destination.is_dir() and not any(destination.iterdir()))
    try:
        return _verify(destination, sizes=sizes, lines=lines, modules=modules)
    except Exception as exc:
        manifest_path = destination / 'verification.json'
        if fresh and manifest_path.exists():
            manifest = json.loads(manifest_path.read_text())
            manifest['error'] = {'type': type(exc).__name__, 'message': str(exc)}
            write_json(manifest_path, manifest)
        raise


def _verify(destination, *, sizes, lines, modules):
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise ValueError('verification output must be empty; retain old evidence and choose a new directory')
    if os.environ.get('UNI_COMPILER_PROFILE'):
        raise ValueError('disable UNI_COMPILER_PROFILE for clock-free verification')
    before = pins()
    manifest = {'format': 'unified.scalability.v2', 'phase': 'incomplete', 'seed': SEED,
                'pins': before, 'workloads': {}, 'edit_scenarios': list(EDIT_SCENARIOS)}
    write_json(destination / 'verification.json', manifest)
    for name in sizes:
        config = {'name': name, 'requested_lines': lines if lines is not None else SIZES[name],
                  'modules': modules if modules is not None else max(2, SIZES[name] // 250 if lines is None else lines // 250)}
        manifest['workloads'][name] = sequence(destination / name / 'work', destination / name / 'verified', config)
        write_json(destination / 'verification.json', manifest)
    if pins() != before:
        raise ValueError('compiler/tool drift during verification')
    manifest['kernel'] = verify_kernel(destination / 'kernel')
    if pins() != before:
        raise ValueError('compiler/tool drift during kernel verification')
    manifest['evidence'] = {name: inventory(destination / name) for name in (*sizes, 'kernel')}
    manifest['immutable_evidence'] = {f'{name}/verified': inventory(destination / name / 'verified') for name in sizes}
    manifest['immutable_evidence']['kernel'] = inventory(destination / 'kernel')
    manifest['phase'] = 'verify'
    write_json(destination / 'verification.json', manifest)
    return manifest


def measure(destination, *, samples=3):
    destination = destination.resolve()
    if samples < 3:
        raise ValueError('at least three measurement rounds are required')
    status = command(['git', 'status', '--porcelain', '--untracked-files=normal'])
    require_success(status)
    if status['stdout']:
        raise ValueError('measurement requires a clean committed compiler checkout')
    manifest = json.loads((destination / 'verification.json').read_text())
    if manifest['phase'] != 'verify' or manifest['pins'] != pins():
        raise ValueError('missing verification or compiler/tool drift')
    for name, expected in manifest['evidence'].items():
        if inventory(destination / name) != expected:
            raise ValueError(f'{name}: source/artifact/evidence drift')
    report_path = destination / 'report.json'
    if report_path.exists() or (destination / 'measurements').exists():
        raise ValueError('measurement evidence already exists; choose a fresh verification directory')
    report = {'phase': 'incomplete', 'samples': samples, 'verification_sha256': sha256((destination / 'verification.json').read_bytes()),
              'commit': command(['git', 'rev-parse', 'HEAD'])['stdout'].strip(), 'rounds': []}
    write_json(report_path, report)
    try:
        for index in range(samples):
            round_result = {}
            for name, config in manifest['workloads'].items():
                round_result[name] = sequence(destination / name / 'work', destination / 'measurements' / str(index) / name,
                                               {'name': name, **config}, timed=True, reference=config)
            report['rounds'].append(round_result)
            write_json(report_path, report)
        if pins() != manifest['pins'] or command(['git', 'status', '--porcelain'])['stdout']:
            raise ValueError('compiler/tool drift during measurement')
        for name, expected in manifest['immutable_evidence'].items():
            if inventory(destination / name) != expected:
                raise ValueError(f'{name}: immutable verification evidence drift')
        report['phase'] = 'measure'
    except Exception as exc:
        report['error'] = {'type': type(exc).__name__, 'message': str(exc)}
        raise
    finally:
        write_json(report_path, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('verify', 'measure'))
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs/scalability')
    parser.add_argument('--sizes', nargs='+', choices=tuple(SIZES), default=list(SIZES))
    parser.add_argument('--lines', type=int)
    parser.add_argument('--modules', type=int)
    parser.add_argument('--samples', type=int, default=3)
    args = parser.parse_args(argv)
    result = verify(args.output, sizes=args.sizes, lines=args.lines, modules=args.modules) if args.phase == 'verify' else measure(args.output, samples=args.samples)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()

"""Hashed configuration parser validation and separated process/guest timings."""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
from functools import lru_cache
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

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.test_config_program import oracle, summary, vectors
from crank_lang.tooling.benchmark_rss import METHOD as RSS_METHOD, prepare_collector, run_with_peak_rss

ROOT = Path(__file__).resolve().parents[2]
WASM = ('direct-wasm', 'clang-wasm')
SEED = 815293
NODE_FLAGS = ['--no-wasm-lazy-compilation']


def discover_tools():
    tools = {name: shutil.which(name) for name in ('clang', 'rustc', 'go', 'zig', 'node')}
    if not all(tools.values()):
        raise RuntimeError(f'Missing tools: {[k for k,v in tools.items() if not v]}')
    return tools


def environment(dest):
    return {**os.environ, 'GOCACHE': str(dest.resolve() / 'go-cache'),
            'ZIG_GLOBAL_CACHE_DIR': str(dest.resolve() / 'zig-global-cache'),
            'ZIG_LOCAL_CACHE_DIR': str(dest.resolve() / 'zig-local-cache')}


def build_commands(dest, tools):
    dest = dest.resolve()
    uni = [sys.executable, str(ROOT/'crank'), 'build', str(ROOT/'benchmarks/config-hashed/config-hashed-report.crk')]
    ports = ROOT/'benchmarks/config-hashed'
    result = {
        'unified-native': [*uni, '--target', 'native', '--release', '--native-artifact', 'exe'],
        'direct-wasm': [*uni, '--target', 'wasm', '--wasm-backend', 'direct', '--release'],
        'clang-wasm': [*uni, '--target', 'wasm', '--release'],
    }
    for key in result:
        result[key] += ['-o', str(dest/key)]
    result.update({
        'c': [tools['clang'], '-std=c11', '-O3', '-g', '-Wall', '-Wextra', '-Werror',
              str(ports/'main.c'), '-o', str(dest/'c/program')],
        'rust': [tools['rustc'], '--edition=2021', '-C', 'opt-level=3', '-C', 'overflow-checks=yes',
                 str(ports/'main.rs'), '-o', str(dest/'rust/program')],
        'go': [tools['go'], 'build', '-trimpath', '-o', str(dest/'go/program'), str(ports/'main.go')],
        'zig': [tools['zig'], 'build-exe', '-O', 'ReleaseSafe', str(ports/'main.zig'),
                '-femit-bin='+str(dest/'zig/program')],
    })
    return result


def command(args, *, data=None, env=None, check=True):
    run = subprocess.run(args, cwd=ROOT, input=data, capture_output=True, env=env, timeout=300)
    if check and run.returncode:
        raise RuntimeError(f'{args}: exit {run.returncode}: {run.stderr.decode(errors="replace")}')
    return run


def artifact(dest, key):
    return dest/key/('module.wasm' if key in WASM else 'program')


def build_all(dest, tools, env=None):
    commands = build_commands(dest, tools)
    for key, args in commands.items():
        (dest/key).mkdir(parents=True, exist_ok=True)
        command(args, env=env or environment(dest))
    return commands


def sha(data):
    return hashlib.sha256(data).hexdigest()


def workloads():
    """Generated decoded trees establish expected output without parsing the wire."""
    result = {}
    for label, count in [('small', 32), ('medium', 256), ('large', 2048)]:
        rng = random.Random(SEED+count)
        entries, lines = [], []
        for i in range(count):
            section = f'section_{i//32}'.encode()
            if i % 32 == 0:
                lines.append(b'['+section+b']')
            key = f'key_{i:06}'.encode()
            value = (f'value-{rng.randrange(100000):05}-'.encode() + 'héllo🙂'.encode() +
                     b'\n\t"\\' + b'x'*(i % 97))
            escaped = value.replace(b'\\', b'\\\\').replace(b'"', b'\\"').replace(b'\n', b'\\n').replace(b'\t', b'\\t')
            lines.append(key+b' = "'+escaped+b'"')
            entries.append((section,key,value))
        wire = b'\r\n'.join(lines)+b'\r\n'
        expected = summary(entries)
        if oracle(wire) != expected:
            raise AssertionError('Generated tree and grammar oracle disagree')
        result[label] = (wire, expected)
    return result


def sources():
    paths = [ROOT/'crank_lang/tooling/benchmark_rss.py', ROOT/'crank_lang/tooling/benchmark_rss.c', ROOT/'tests/test_benchmark_rss.py', ROOT/'tests/test_config_rss.py', ROOT/'crank.py', *ROOT.glob('crank_lang/**/*.py'), *ROOT.glob('tools/**/*.py'), *ROOT.glob('runtime/c/*.h'), *ROOT.glob('runtime/js/*.mjs'), *ROOT.glob('tools/**/*.mjs'),
             *ROOT.glob('core/*.crk'), *ROOT.glob('benchmarks/config-hashed/main.*'), ROOT/'benchmarks/config-hashed/config_hashed.crk',
             ROOT/'benchmarks/config-hashed/config-hashed-report.crk', ROOT/'tests/test_config_program.py',
             *ROOT.glob('examples/config/*.cfg'), ROOT/'tests/test_config_benchmarks.py', ROOT/'tests/test_config_hashed.py', ROOT/'tests/test_config_hashed_harness.py',
             ROOT/'benchmarks/config-hashed/README.md', ROOT/'docs/reports/config-hashed.md']
    return {str(p.relative_to(ROOT)): sha(p.read_bytes()) for p in sorted(set(paths))}


def inventory(dest, keys):
    return {k: {'bytes': artifact(dest,k).stat().st_size,
                'sha256': sha(artifact(dest,k).read_bytes())} for k in keys}


def memory_limits(binary):
    """Record emitted local memory limits outside measured intervals."""
    from crank_lang.backends.shared.resource_profile import _sections
    from crank_lang.backends.shared.wasm_reader import WasmReader
    memory = WasmReader(_sections(binary).get(5, b'\0'))
    if memory.leb() != 1:
        raise ValueError('expected exactly one local memory')
    flags = memory.leb()
    if flags not in (0, 1):
        raise ValueError('expected unshared memory32')
    initial = memory.leb()
    maximum = memory.leb() if flags else None
    if memory:
        raise ValueError('unexpected memory-section bytes')
    return {'page_bytes': 65536, 'initial_pages': initial,
            'maximum_pages': maximum,
            'initial_bytes': initial * 65536,
            'maximum_bytes': None if maximum is None else maximum * 65536}


def execution_args(dest, key, tools, expected, warmups=0):
    if key not in WASM:
        return [str(artifact(dest,key))]
    return [tools['node'], *NODE_FLAGS, str(ROOT/'tools/bench/benchmark_programs_wasm.mjs'),
            str(artifact(dest,key)), str(warmups), str(expected[0]),
            base64.b64encode(expected[1]).decode()]


def execute(dest, key, tools, wire, expected, warmups=0):
    args = execution_args(dest,key,tools,expected,warmups)
    start = time.perf_counter_ns()
    run = command(args, data=wire, check=False)
    elapsed = (time.perf_counter_ns()-start)/1e6
    metrics = {'process_ms': elapsed}
    if key in WASM:
        if run.returncode:
            raise RuntimeError(run.stderr.decode(errors='replace'))
        record = json.loads(run.stdout)
        actual = (record.pop('status'), base64.b64decode(record.pop('stdout_base64'),validate=True))
        if record.pop('consumed_bytes') != len(wire):
            raise AssertionError('Guest did not consume full input')
        metrics.update(record)
    else:
        actual = (run.returncode,run.stdout)
    if actual != expected:
        raise AssertionError(f'{key}: expected {expected!r}, got {actual!r}')
    return metrics


def text_hash(data):
    """Independent copy of core.text.hash_bytes_unstable (seeded multiply-mix)."""
    mask, k, h = 2**64 - 1, 11400714819323198485, 2611923443488327891
    n = len(data)
    h ^= n
    if n >= 8:
        words = [data[i:i + 8] for i in range(0, n - 8, 8)] + [data[n - 8:], bytes(8)]
    elif n >= 4:
        words = [data[:4] + data[n - 4:], bytes(8)]
    else:
        words = [bytes([data[n - 1], data[n // 2], data[0]]) if n else b'', bytes(8)]
    for word in words:
        h = ((h ^ int.from_bytes(word, 'little')) * k) & mask
        h ^= h >> 32
    return h


@lru_cache(maxsize=1)
def collision_cases():
    """Independent Python generation; adversarial correctness, not timed inputs."""
    section = b'collision'
    keys = []
    candidate = 0
    while len(keys) < 240:
        key = f'k{candidate:08d}'.encode()
        if text_hash(section + b'\0' + key) % 1024 == 0:
            keys.append(key)
        candidate += 1
    wire = b'[collision]\n' + b'\n'.join(k+b'="value"' for k in keys)
    duplicate = wire + b'\n' + keys[120] + b'="duplicate"'
    malformed = wire + b'\n' + keys[120] + b'="bad\\'
    return tuple((w, oracle(w)) for w in (wire, duplicate, malformed))


def verification_cases():
    unique = dict(vectors())
    for wire, expected in workloads().values():
        unique[wire] = expected
    unique.update(collision_cases())
    return unique


def verification_fingerprint():
    return sha(json.dumps([(sha(w), e[0], e[1].hex()) for w,e in verification_cases().items()],
                          separators=(",", ":")).encode())


def collect_peak_rss(dest, key, tools, wire, expected):
    """One separate Linux child-process peak RSS observation, checked exactly."""
    run = run_with_peak_rss(execution_args(dest,key,tools,expected),
                            input=wire, cwd=ROOT, timeout=300)
    if key in WASM:
        if run.returncode:
            raise RuntimeError(f'RSS Node host failed ({run.returncode}): '+run.stderr.decode(errors='replace'))
        try:
            result = json.loads(run.stdout)
            actual = (result['status'],base64.b64decode(result['stdout_base64'],validate=True))
            consumed = result['consumed_bytes']
        except (ValueError, KeyError, TypeError) as error:
            raise RuntimeError('Invalid RSS guest result; stderr: '+run.stderr.decode(errors='replace')) from error
        if consumed != len(wire):
            raise AssertionError(f'RSS guest consumed {consumed} of {len(wire)} bytes; stderr: {run.stderr!r}')
    else:
        actual = (run.returncode,run.stdout)
    if actual != expected:
        raise AssertionError(f'{key} RSS run: expected {expected!r}, got {actual!r}; stderr: {run.stderr!r}')
    if type(run.peak_rss_kib) is not int or run.peak_rss_kib < 0:
        raise RuntimeError(f'{key}: missing or invalid Linux child peak RSS')
    return run.peak_rss_kib


def verify(dest, tools):
    unique = verification_cases()
    counts = {}
    for key in build_commands(dest,tools):
        for wire, expected in unique.items():
            execute(dest,key,tools,wire,expected)
        counts[key] = len(unique)
        if key in WASM:
            for wire, expected in workloads().values():
                execute(dest,key,tools,wire,expected,3)
            counts[key] += 12  # Three warmups plus fourth call for each input.
    return counts


def stats(values):
    return {'median': statistics.median(values), 'min': min(values), 'max': max(values)}


def render(report):
    lines = ['# Hashed configuration parser benchmark', '',
             'Experimental local measurements; all variants implement the same byte grammar, own decoded fields, and use a chained hash index for duplicate detection.', '',
             'Native timings include process startup, stdin/stdout and cleanup. Wasm guest timings exclude Node startup, module compilation and instantiation. These columns are not directly comparable.', '',
             '| Variant | Artifact bytes | Full build ms, median [min–max] |',
             '| --- | ---: | ---: |']
    def cell(xs):
        s=stats(xs)
        return f'{s["median"]:.3f} [{s["min"]:.3f}–{s["max"]:.3f}]'
    for key,item in report['artifacts'].items():
        lines.append(f'| {key} | {item["bytes"]} | {cell([r["ms"] for r in report["build_samples"] if r["variant"]==key])} |')
    lines += ['', '| Input | Variant | Mode | Process ms | Guest ms | Module compile ms | Instantiate ms |',
              '| --- | --- | --- | ---: | ---: | ---: | ---: |']
    for size in report['workloads']:
        for key in report['artifacts']:
            for mode in (['first','fourth'] if key in WASM else ['process']):
                rows=[r['metrics'] for r in report['samples'] if (r['input'],r['variant'],r['mode'])==(size,key,mode)]
                cells=[cell([r[m] for r in rows]) if m in rows[0] else '—'
                       for m in ['process_ms','guest_ms','compile_ms','instantiate_ms']]
                lines.append(f'| {size} | {key} | {mode} | '+ ' | '.join(cells)+' |')
    if report.get('rss_kib'):
        lines += ['', '| Variant | Large-input whole-process peak RSS (Linux KiB) |', '| --- | ---: |']
        for key, value in report['rss_kib'].items():
            lines.append(f'| {key} | {value} |')
    else:
        lines += ['', 'Peak RSS is missing from this historical record. Current measurement runs require Linux wait4 RSS for every variant; no memory-footprint comparison is established for this record.']
    lines += ['', 'Wasm uses default growable memory, not a fixed-page budget:', '',
              '| Variant | Initial pages (64 KiB) | Declared maximum pages |',
              '| --- | ---: | ---: |']
    for key, limits in report['wasm_memory'].items():
        maximum = limits['maximum_pages']
        lines.append(f'| {key} | {limits["initial_pages"]} | {maximum if maximum is not None else "not declared"} |')
    lines += ['', '## Method and limitations', '',
              f'- {report["rounds"]} seeded randomized rounds; independent build and execution orders. Every result checked against an independent oracle; fourth-call samples have three checked warmups on a fresh instance.',
              '- Warm, unmanaged OS/toolchain caches. Full build means the complete command invocation, including artifact generation; cached Go/Zig builds may reuse compiler work.',
              '- Project-only quiet window, no machine-wide isolation. Range is observed min–max, not a confidence interval. No causal V8 tiering or universal speedup claim.',
              '- Chained duplicate indexes use the same fixed byte hash and composite keys. Crafted collisions can still cause quadratic behavior; there is no worst-case or security guarantee. Unicode validator implementations and allocator/runtime behavior differ; Go includes GC. No equal-OOM or equal-peak-memory guarantee across language runtimes.',
              '- Artifact sizes are as-built, unstripped and include differing debug metadata/runtime payloads. Clang Wasm and native Unified retain default debug settings; see exact commands.',
              '- RSS is a mandatory separate single large-input, first-call/process observation from Linux wait4 of the exact target child, in KiB. It includes the whole process, Node runtime and Go GC; it is not live parser heap usage and is outside timed samples.',
              '- Fourth-mode process wall includes all four calls; guest_ms times only the fourth. Native process wall and Wasm first/fourth guest time are distinct metrics. Fourth-call timing may include tiering and allocator reuse; it is not guaranteed steady state.',
              '', 'Exact commands, tool versions, source/artifact/input hashes, all samples and separate RSS observations are in raw.json.', '']
    return '\n'.join(lines)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['verify','measure'])
    parser.add_argument('--output-dir',type=Path,required=True)
    parser.add_argument('--samples',type=int,default=5)
    args=parser.parse_args()
    if args.samples < 3:
        parser.error('--samples must be at least 3')
    if args.phase == 'measure' and (not sys.platform.startswith('linux') or not hasattr(os, 'wait4')):
        parser.error('measurement requires Linux wait4 child peak RSS collection')
    dest=args.output_dir.resolve()
    if args.phase == 'measure' and any((dest/name).exists() for name in ('raw.json', 'report.md')):
        parser.error('measurement output already exists; choose a fresh directory')
    if args.phase == 'measure' and command(['git','status','--porcelain']).stdout.strip():
        parser.error('measurement requires a clean committed source snapshot')
    dest.mkdir(parents=True,exist_ok=True)
    rss_collector=None
    if args.phase == 'measure':
        try:
            prepared=prepare_collector()
            collector_dir=dest/'rss-collector'
            collector_dir.mkdir(parents=True,exist_ok=True)
            binary=collector_dir/'rss-supervisor'
            source=collector_dir/'benchmark_rss.c'
            shutil.copy2(prepared['binary'],binary)
            shutil.copy2(prepared['source'],source)
            if sha(binary.read_bytes()) != prepared['binary_sha256'] or sha(source.read_bytes()) != prepared['source_sha256']:
                raise RuntimeError('preserved RSS collector differs from prepared collector')
            rss_collector={**prepared, 'build_binary':prepared['binary'], 'build_source':prepared['source'],
                           'binary':str(binary), 'source':str(source)}
        except Exception as error:
            parser.error(f'Linux child RSS collection is unavailable: {error}')
    tools=discover_tools()
    before=sources()
    cases_before=verification_fingerprint()
    commands=build_all(dest,tools)
    artifacts=inventory(dest,commands)
    checked=verify(dest,tools)
    report={'format':'unified.config-hashed-benchmark.v1','seed':SEED,'rounds':args.samples,
            'started_utc':datetime.now(timezone.utc).isoformat(),
            'verification_fingerprint':cases_before,
            'git_commit':command(['git','rev-parse','HEAD']).stdout.decode().strip(),
            'git_status':command(['git','status','--porcelain']).stdout.decode(),
            'platform':platform.platform(),'python':sys.version,'commands':commands,
            'cpu_model':next((line.split(':',1)[1].strip() for line in Path('/proc/cpuinfo').read_text().splitlines()
                             if line.startswith('model name')), 'unknown') if Path('/proc/cpuinfo').exists() else 'unknown',
            'tools':{k:command([v,'version' if k in ('go','zig') else '--version']).stdout.decode().strip() for k,v in tools.items()},
            'node_flags':NODE_FLAGS,'sources':before,'artifacts':artifacts,'verified_cases':checked,
            'wasm_memory': {key: memory_limits(artifact(dest,key).read_bytes()) for key in WASM},
            'algorithm': {'index': 'ports: separate chaining; Crank: open addressing', 'initial_buckets': 8,
                          'key': 'section bytes + NUL + key bytes',
                          'hash_initial': 7, 'hash_multiplier': 31,
                          'hash_modulus': 1000000007,
                          'collision_cases': len(collision_cases())},
            'workloads':{k:{'bytes':len(w),'sha256':sha(w),'expected_status':e[0],'expected_stdout':e[1].decode()} for k,(w,e) in workloads().items()}}
    if args.phase=='measure':
        report.update(build_samples=[],samples=[],rss_kib={})
        rng=random.Random(SEED)
        for round_id in range(args.samples):
            order=list(commands)
            rng.shuffle(order)
            for key in order:
                start=time.perf_counter_ns()
                command(commands[key],env=environment(dest))
                report['build_samples'].append({'round':round_id,'variant':key,'ms':(time.perf_counter_ns()-start)/1e6})
            if inventory(dest,commands)!=artifacts:
                raise AssertionError('Artifacts changed on rebuild')
            jobs=[(size,key,mode) for size in workloads() for key in commands
                  for mode in (['first','fourth'] if key in WASM else ['process'])]
            rng.shuffle(jobs)
            data=workloads()
            for size,key,mode in jobs:
                wire,expected=data[size]
                metrics=execute(dest,key,tools,wire,expected,3 if mode=='fourth' else 0)
                report['samples'].append({'round':round_id,'input':size,'variant':key,'mode':mode,'metrics':metrics})
            print(f'Round {round_id+1}/{args.samples} checked',flush=True)
        wire,expected=workloads()['large']
        for key in commands:
            report['rss_kib'][key]=collect_peak_rss(dest,key,tools,wire,expected)
        report['rss_method']={
            'method':RSS_METHOD, 'collector_build':rss_collector,
            'collector':'Linux wait4 of the exact target child in an isolated supervisor',
            'unit':'KiB', 'input':'large', 'observations_per_variant':1,
            'invocation':'one native process or Wasm first-call process/instance',
            'scope':'whole target process peak, including Node runtime and Go GC; not live parser heap',
            'kernel_granularity':'a reported zero is retained as a valid wait4 observation; no selective retries',
            'separate_from_timed_samples':True,
        }
        report['report_note']='Project-only quiet window; warm unmanaged caches; no machine-wide isolation.'
    if rss_collector is not None:
        if sha(Path(rss_collector['binary']).read_bytes()) != rss_collector['binary_sha256'] or sha(Path(rss_collector['source']).read_bytes()) != rss_collector['source_sha256']:
            raise AssertionError('Preserved RSS collector changed during run')
        if sha(Path(rss_collector['build_binary']).read_bytes()) != rss_collector['binary_sha256']:
            raise AssertionError('Executed RSS collector changed during run')
    if sources()!=before or inventory(dest,commands)!=artifacts or verification_fingerprint()!=cases_before:
        raise AssertionError('Sources/artifacts changed during run')
    report['post_hashes_verified']=True
    (dest/('raw.json' if args.phase=='measure' else 'verification.json')).write_text(json.dumps(report,indent=2)+'\n')
    if args.phase=='measure':
        (dest/'report.md').write_text(render(report))
    print(f'{args.phase}: {sum(checked.values())} preflight comparisons passed',flush=True)


if __name__=='__main__':
    main()

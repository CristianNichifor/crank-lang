"""Paired measurements of frozen Wasm modules and the current Unified compiler."""
import argparse
import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_programs as programs

ROOT = programs.ROOT
BASELINE = '8dd12936f081912ca57be2afe8955cc5a69cf4d3'
ARCHIVE = ROOT / 'benchmarks/programs/results/local-2026-12-04.json'
FROZEN = ROOT / 'outputs/program-benchmarks'
OUT = ROOT / 'outputs/scalar-locals'
RUNNER = ROOT / 'tools/bench/benchmark_programs_wasm.mjs'
REVISIONS = ('baseline', 'candidate')
WARMUPS = 3

# Run each compiler's own code in its own Python interpreter. Only the marked
# intervals are sampled. Import and interpreter startup are in the full CLI rows.
STAGES = """
import json, sys, time
from pathlib import Path
from tools.bench.benchmark_programs import frontend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, build
source, dest = map(Path, sys.argv[1:])
a = time.perf_counter_ns()
typed = frontend(source)
b = time.perf_counter_ns()
DirectWasmBackend(typed).generate()
c = time.perf_counter_ns()
build(typed, dest)
d = time.perf_counter_ns()
print(json.dumps(dict(frontend_ms=(b-a)/1e6, emit_ms=(c-b)/1e6, artifacts_ms=(d-c)/1e6)))
"""


def utc():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    return programs.digest(path.read_bytes())


def standard_sections_hash(path):
    """Fingerprint the executable module sections, excluding custom debug/name data."""
    data = path.read_bytes()
    if data[:8] != b'\0asm\x01\0\0\0':
        raise ValueError(f'invalid module header: {path}')
    offset = 8
    sections = bytearray()
    while offset < len(data):
        start = offset
        section = data[offset]
        offset += 1
        length = 0
        for shift in range(0, 35, 7):
            byte = data[offset]
            offset += 1
            length |= (byte & 127) << shift
            if byte < 128:
                break
        else:
            raise ValueError(f'invalid section length: {path}')
        offset += length
        if offset > len(data):
            raise ValueError(f'truncated section: {path}')
        if section:
            sections.extend(data[start:offset])
    return programs.digest(sections)


def source_root(revision):
    return OUT / 'baseline-source' if revision == 'baseline' else ROOT


def module_path(revision, name, backend):
    root = FROZEN if revision == 'baseline' else OUT / 'candidate'
    return programs.artifact(root / name, backend)


def build_args(revision, name, kind, dest):
    root = source_root(revision)
    source = root / 'examples' / (programs.SOURCES[name] + '.crk')
    flags = {
        'direct-wasm': ['--target', 'wasm', '--wasm-backend', 'direct', '--release'],
        'clang-wasm': ['--target', 'wasm', '--release'],
        'native-default': ['--target', 'native', '--release'],
        'native-exe': ['--target', 'native', '--release', '--native-artifact', 'exe'],
    }
    return [sys.executable, str(root / 'crank'), 'build', str(source), *flags[kind], '-o', str(dest)]


def compile_sources(archive):
    # Extract the measured compiler files from version control as data. The
    # archived source hashes also protect against selecting a different baseline.
    files = [p for p in archive['source_sha256'] if not p.startswith('benchmarks/programs/')]
    for rel in files:
        dest = source_root('baseline') / rel
        data = programs.command(['git', 'show', BASELINE + ':' + rel]).stdout
        if programs.digest(data) != archive['source_sha256'][rel]:
            raise ValueError(f'baseline source hash mismatch: {rel}')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return files


def inputs():
    return {'expressions': programs.expressions(), 'packets': programs.packets()}


def system():
    tools = {name: shutil.which(name) for name in ('node', 'clang')}
    info = programs.system_info({**tools, 'zig': None})
    del info['zig_available'], info['tools']['zig']
    return info


def current_inputs(cases):
    return {name: {c.name: c.metadata() for c in values} for name, values in cases.items()}


def run_wasm(node, path, case, warmups):
    args = [node, *programs.NODE_FLAGS, RUNNER, path]
    if warmups:
        args += [str(warmups), str(case.status), base64.b64encode(case.stdout).decode()]
    start = time.perf_counter_ns()
    run = programs.command(args, data=case.data, timeout=30)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    m = json.loads(run.stdout)
    programs.check_outcome(case, m.pop('status'), base64.b64decode(m.pop('stdout_base64'), validate=True), str(path))
    if m.pop('consumed_bytes') != len(case.data):
        raise ValueError(f'incomplete input consumption: {path} {case.name}')
    return {'process_ms': elapsed, **m}


def prepare():
    archive = json.loads(ARCHIVE.read_bytes())
    cases = inputs()
    data = current_inputs(cases)
    if data != archive['inputs']:
        raise ValueError('dataset changed since baseline')
    files = compile_sources(archive)
    out = {'archive_sha256': sha(ARCHIVE), 'baseline_revision': BASELINE, 'system': system(),
           'source_sha256': programs.file_hashes([ROOT / p for p in [*files, 'tools/bench/benchmark_scalar_locals.py']]),
           'inputs': data, 'modules': {}, 'correctness': {}}
    node = out['system']['tools']['node']
    for name, values in cases.items():
        out['modules'][name] = {}
        for backend in programs.WASM:
            baseline = module_path('baseline', name, backend)
            if sha(baseline) != archive['workloads'][name]['artifacts'][backend]['sha256']:
                raise ValueError(f'archived module changed: {baseline}')
            dest = module_path('candidate', name, backend).parent
            programs.command(build_args('candidate', name, backend, dest))
            for rev in REVISIONS:
                path = module_path(rev, name, backend)
                key = rev + '/' + backend
                out['modules'][name][key] = {
                    'sha256': sha(path), 'bytes': path.stat().st_size,
                    'standard_sections_sha256': standard_sections_hash(path),
                }
                for case in values:
                    run_wasm(node, path, case, 0)
                run_wasm(node, path, values[0], WARMUPS)
                out['correctness'][name + '/' + key] = len(values)
        # Check the imported baseline compiler can independently reproduce the
        # exact historical direct module before including it in build timings.
        reproduced = OUT / 'baseline-reproduction' / name
        programs.command(build_args('baseline', name, 'direct-wasm', reproduced))
        if sha(reproduced / 'module.wasm') != out['modules'][name]['baseline/direct-wasm']['sha256']:
            raise ValueError(f'baseline reproduction failed for {name}')
        native = OUT / 'candidate' / name / 'native-exe'
        programs.command(build_args('candidate', name, 'native-exe', native))
        for case in values:
            run = programs.command([native / 'program'], data=case.data, check=False)
            programs.check_outcome(case, run.returncode, run.stdout, 'exe-only')
        out['correctness'][name + '/native-exe'] = len(values)
    programs.write_json(OUT / 'validated.json', out)
    print(out['correctness'], flush=True)


def check_frozen(record, cases):
    if current_inputs(cases) != record['inputs'] or sha(ARCHIVE) != record['archive_sha256']:
        raise ValueError('dataset or baseline archive changed')
    if system()['versions'] != record['system']['versions']:
        raise ValueError('toolchain changed')
    for rel, expected in record['source_sha256'].items():
        if sha(ROOT / rel) != expected:
            raise ValueError(f'candidate source changed: {rel}')
    archive = json.loads(ARCHIVE.read_bytes())
    for rel in record['source_sha256']:
        if rel in archive['source_sha256'] and sha(source_root('baseline') / rel) != archive['source_sha256'][rel]:
            raise ValueError(f'frozen source changed: {rel}')
    for name, variants in record['modules'].items():
        for key, meta in variants.items():
            rev, backend = key.split('/')
            if sha(module_path(rev, name, backend)) != meta['sha256']:
                raise ValueError(f'frozen artifact changed: {name} {key}')


def runtime_samples(record, cases, rng):
    samples = []
    node = record['system']['tools']['node']
    for round_index in range(15):
        jobs = []
        for name, values in cases.items():
            for case in values:
                if case.name not in programs.SIZES:
                    continue
                for rev in REVISIONS:
                    for backend in programs.WASM:
                        for warm in (0, WARMUPS):
                            count = (10 if warm else 15) if case.name == 'large' else 5
                            if round_index < count:
                                jobs.append((name, case, rev, backend, warm))
        rng.shuffle(jobs)
        for name, case, rev, backend, warm in jobs:
            m = run_wasm(node, module_path(rev, name, backend), case, warm)
            samples.append(dict(workload=name, size=case.name, revision=rev, backend=backend,
                                round=round_index + 1, warmups=warm, **m))
    return samples


def build_samples(rng):
    jobs = [(name, rev, key) for name in programs.SOURCES for rev in REVISIONS
            for key in ('stages', 'direct-wasm', 'clang-wasm', 'native-default', 'native-exe')
            if rev == 'candidate' or key in ('stages', 'direct-wasm')]
    samples = []
    for round_index in range(5):
        rng.shuffle(jobs)
        for name, rev, key in jobs:
            root = source_root(rev)
            dest = OUT / 'build-timing' / rev / name / key
            if key == 'stages':
                source = root / 'examples' / (programs.SOURCES[name] + '.crk')
                args = [sys.executable, '-c', STAGES, str(source), str(dest)]
                run = subprocess.run(args, cwd=root, capture_output=True, check=True, timeout=30)
                metrics = json.loads(run.stdout)
            else:
                args = build_args(rev, name, key, dest)
                start = time.perf_counter_ns()
                programs.command(args)
                metrics = {'cli_ms': (time.perf_counter_ns() - start) / 1e6}
            samples.append(dict(workload=name, revision=rev, kind=key, round=round_index + 1, **metrics))
    return samples


def measure():
    record = json.loads((OUT / 'validated.json').read_bytes())
    cases = inputs()
    check_frozen(record, cases)
    rng = random.Random(programs.SEED)
    record.update(utc_start=utc(), seed=programs.SEED, host_warmups=WARMUPS,
                  measurement_system=system(), runtime_samples=runtime_samples(record, cases, rng))
    record['build_samples'] = build_samples(rng)
    record['build_commands'] = {}
    for sample in record['build_samples']:
        name, rev, key = (sample[k] for k in ('workload', 'revision', 'kind'))
        if key != 'stages':
            dest = OUT / 'build-timing' / rev / name / key
            record['build_commands']['/'.join((name, rev, key))] = build_args(rev, name, key, dest)
    record['utc_end'] = utc()
    check_frozen(record, cases)
    programs.write_json(OUT / 'report.json', record)
    print(OUT / 'report.json', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'measure'])
    action = parser.parse_args().action
    if action == 'prepare':
        prepare()
    else:
        measure()

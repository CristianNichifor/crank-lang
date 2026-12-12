"""Reproduce the scalar-local baseline and measure error-result writes on the same inputs."""
import argparse
import json
from pathlib import Path
import random
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_programs as programs
from tools.bench.benchmark_scalar_locals import STAGES, run_wasm, sha, standard_sections_hash, system, utc

ROOT = programs.ROOT
BASELINE = 'a7bfcfa22b1af948b442bd822e2b45f26d4e724e'
ARCHIVE = ROOT / 'benchmarks/programs/results/scalar-locals-2026-12-04.json'
FROZEN = ROOT / 'outputs/scalar-locals/candidate'
OUT = ROOT / 'outputs/error-results'
SNAPSHOT = OUT / 'baseline-source'
REVISIONS = ('baseline', 'candidate')
INPUTS = (('expressions', 'medium'), ('expressions', 'large'), ('packets', 'large'))
FRESH, WARM, WARMUPS, BUILDS = 15, 10, 3, 5


def path_for(revision, workload, backend):
    root = FROZEN if revision == 'baseline' else OUT / 'candidate'
    return programs.artifact(root / workload, backend)


def compile_cli(root, workload, backend, dest):
    source = root / 'examples' / (programs.SOURCES[workload] + '.crk')
    flags = ['--wasm-backend', 'direct'] if backend == 'direct-wasm' else ['--release']
    return [sys.executable, str(root / 'crank'), 'build', str(source), '--target', 'wasm', *flags, '-o', str(dest)]


def datasets():
    return {'expressions': programs.expressions(), 'packets': programs.packets()}


def metadata(cases):
    return {name: {c.name: c.metadata() for c in values} for name, values in cases.items()}


def verify_hashes(record, cases):
    if sha(ARCHIVE) != record['previous_archive_sha256'] or metadata(cases) != record['inputs']:
        raise ValueError('archived report or input changed')
    if system()['versions'] != record['validation_system']['versions']:
        raise ValueError('tool versions changed')
    for root, fields in [(ROOT, 'source_sha256'), (SNAPSHOT, 'baseline_source_sha256')]:
        for rel, expected in record[fields].items():
            if sha(root / rel) != expected:
                raise ValueError(f'{root / rel} changed')
    for workload, variants in record['modules'].items():
        for key, info in variants.items():
            rev, backend = key.split('/')
            if sha(path_for(rev, workload, backend)) != info['sha256']:
                raise ValueError(f'{workload}/{key} changed')


def prepare():
    archive = json.loads(ARCHIVE.read_bytes())
    for rel, expected in archive['source_sha256'].items():
        data = programs.command(['git', 'show', BASELINE + ':' + rel]).stdout
        if programs.digest(data) != expected:
            raise ValueError(f'{rel} in baseline commit differs from measured scalar-local source')
        dest = SNAPSHOT / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    cases = datasets()
    if metadata(cases) != archive['inputs']:
        raise ValueError('generated workloads differ from the scalar-local experiment')
    files = [ROOT / rel for rel in archive['source_sha256']] + [Path(__file__).resolve()]
    record = dict(baseline_revision=BASELINE, previous_archive_sha256=sha(ARCHIVE),
                  baseline_source_sha256=archive['source_sha256'], source_sha256=programs.file_hashes(files),
                  validation_system=system(), inputs=metadata(cases), modules={}, checks={}, commands={})
    for name, values in cases.items():
        record['modules'][name] = {}
        for backend in programs.WASM:
            baseline = path_for('baseline', name, backend)
            if sha(baseline) != archive['modules'][name]['candidate/' + backend]['sha256']:
                raise ValueError(f'{baseline} differs from archived module')
            dest = path_for('candidate', name, backend).parent
            args = compile_cli(ROOT, name, backend, dest)
            record['commands'][name + '/' + backend] = args
            programs.command(args)
            for rev in REVISIONS:
                path = path_for(rev, name, backend)
                key = rev + '/' + backend
                record['modules'][name][key] = dict(bytes=path.stat().st_size, sha256=sha(path),
                                                     standard_sections_sha256=standard_sections_hash(path))
                for case in values:
                    run_wasm(record['validation_system']['tools']['node'], path, case, 0)
                record['checks'][name + '/' + key] = len(values)
        reproduction = OUT / 'baseline-reproduction' / name
        programs.command(compile_cli(SNAPSHOT, name, 'direct-wasm', reproduction))
        if sha(reproduction / 'module.wasm') != sha(path_for('baseline', name, 'direct-wasm')):
            raise ValueError(f'baseline direct reproduction failed for {name}')
    verify_hashes(record, cases)
    programs.write_json(OUT / 'validated.json', record)
    print(record['checks'])


def runtime(record, cases, rng):
    node = record['measurement_system']['tools']['node']
    samples = []
    sizes = {name: {c.name: c for c in values} for name, values in cases.items()}
    for turn in range(FRESH):
        jobs = [(name, size, rev, backend, warmups) for name, size in INPUTS for rev in REVISIONS
                for backend in programs.WASM for warmups in (0, WARMUPS) if not warmups or turn < WARM]
        rng.shuffle(jobs)
        for name, size, rev, backend, warmups in jobs:
            values = run_wasm(node, path_for(rev, name, backend), sizes[name][size], warmups)
            samples.append(dict(round=turn + 1, workload=name, size=size, revision=rev,
                                backend=backend, warmups=warmups, **values))
    return samples


def measure():
    record = json.loads((OUT / 'validated.json').read_bytes())
    cases = datasets()
    verify_hashes(record, cases)
    rng = random.Random(programs.SEED)
    record.update(measurement_system=system(), utc_start=utc(), seed=programs.SEED,
                  rounds=dict(fresh=FRESH, warmed=WARM, warmups=WARMUPS, builds=BUILDS))
    record['runtime_samples'] = runtime(record, cases, rng)
    builds = []
    for turn in range(BUILDS):
        jobs = [(name, rev, phase) for name in programs.SOURCES for rev in REVISIONS
                for phase in ('stages', 'direct-wasm')]
        rng.shuffle(jobs)
        for name, rev, phase in jobs:
            root = SNAPSHOT if rev == 'baseline' else ROOT
            dest = OUT / 'build-timing' / rev / name / phase
            if phase == 'stages':
                source = root / 'examples' / (programs.SOURCES[name] + '.crk')
                args = [sys.executable, '-c', STAGES, str(source), str(dest)]
                run = subprocess.run(args, cwd=root, capture_output=True, check=True, timeout=30)
                values = json.loads(run.stdout)
            else:
                args = compile_cli(root, name, phase, dest)
                start = time.perf_counter_ns()
                programs.command(args)
                values = {'cli_ms': (time.perf_counter_ns() - start) / 1e6}
            record['commands']['/'.join(('measured', name, rev, phase))] = args
            builds.append(dict(round=turn + 1, workload=name, revision=rev, phase=phase, **values))
    record.update(build_samples=builds, utc_end=utc())
    verify_hashes(record, cases)
    programs.write_json(OUT / 'report.json', record)
    print(OUT / 'report.json')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'measure'])
    if parser.parse_args().action == 'prepare':
        prepare()
    else:
        measure()

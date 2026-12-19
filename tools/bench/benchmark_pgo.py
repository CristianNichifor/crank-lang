"""Measure Clang instrumentation PGO on identical Crank-emitted C, without changing builds.

Linux probe. Train only on medium input and measure on large input. Every
execution checks the independent workload oracle. Timings include process
startup and pipes. They are evidence for tooling, not a performance gate.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_programs as programs


def checked_run(binary, case, env=None):
    start = time.perf_counter_ns()
    run = programs.command([binary], data=case.data, env=env, check=False)
    elapsed = time.perf_counter_ns() - start
    programs.check_outcome(case, run.returncode, run.stdout, binary.name)
    if run.stderr:
        raise RuntimeError(run.stderr.decode(errors='replace'))
    return elapsed


def paired(binaries, case, samples):
    if samples < 2 or samples % 2:
        raise ValueError('samples must be positive and even')
    rows = []
    for i in range(samples):
        order = list(binaries) if i % 2 == 0 else list(reversed(binaries))
        rows.append({key: checked_run(binaries[key], case) for key in order})
    return {'samples_ns': rows, 'median_pgo_over_plain': statistics.median(
        row['pgo'] / row['plain'] for row in rows)}


def measure(workload, samples, folder):
    cases = {case.name: case for case in programs.GENERATORS[workload]()}
    train, held = cases['medium'], cases['large']
    if train.data == held.data:
        raise ValueError('training and measured inputs must differ')
    programs.command([sys.executable, programs.ROOT / 'crank', 'build', programs.source_path(workload),
                      '--release', '--target', 'native', '--native-artifact', 'exe',
                      '--native-lto', 'none', '-o', folder])
    source = folder / 'module.c'
    facts = json.loads((folder / 'build.json').read_text())
    flags = facts['compile']
    clang = Path(shutil.which(flags[0])).resolve()
    profdata = clang.with_name('llvm-profdata')
    if not profdata.is_file():
        profdata = 'llvm-profdata'
    raw, merged = folder / 'train.profraw', folder / 'train.profdata'

    def compile_as(name, *extra):
        binary = folder / name
        programs.command([*flags, *extra, source, '-pie', '-lm', '-o', binary])
        return binary

    plain = compile_as('plain')
    collector = compile_as('collector', '-fprofile-instr-generate')
    checked_run(collector, train, {**os.environ, 'LLVM_PROFILE_FILE': str(raw)})
    programs.command([profdata, 'merge', raw, '-o', merged])
    pgo = compile_as('pgo', f'-fprofile-instr-use={merged}')
    binaries = {'plain': plain, 'pgo': pgo}
    for binary in binaries.values():
        for case in cases.values():
            checked_run(binary, case)
    return {'workload': workload, 'clang': facts['clang'], 'flags': flags,
            'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'training': train.name, 'measured': held.name, 'validated_cases': len(cases),
            'size_bytes': {k: v.stat().st_size for k, v in binaries.items()},
            **paired(binaries, held, samples)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workload', choices=['word-count', 'json'])
    parser.add_argument('--samples', type=int, default=10)
    args = parser.parse_args()
    if args.samples < 2 or args.samples % 2:
        parser.error('--samples must be positive and even')
    with tempfile.TemporaryDirectory(prefix='crank-pgo-') as name:
        print(json.dumps(measure(args.workload, args.samples, Path(name)), indent=2))


if __name__ == '__main__':
    main()

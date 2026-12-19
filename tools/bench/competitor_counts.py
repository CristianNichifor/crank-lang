"""Report whole-process Cachegrind instruction counts for validated native ports.

    python tools/bench/benchmark_programs.py validate --workloads packets word-count --output outputs/ports
    python -m tools.bench.competitor_counts outputs/ports > outputs/counts.json

Requires Valgrind and a trusted local validation directory. Includes startup
and exit. Uses a regular file for stdin to avoid scheduler-dependent pipe
chunking. Go runs with one logical processor but its runtime can still vary.
The raw samples and medians are descriptive only. No regression thresholds.
"""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile

from scripts.bench_cachegrind import parse_cachegrind
from tools.bench import benchmark_programs as bp


def count(program, case, directory):
    profile = directory / 'profile'
    profile.unlink(missing_ok=True)
    with (directory / 'input').open('rb') as stdin:
        result = subprocess.run(['valgrind', '--tool=cachegrind', '--cachegrind-out-file=profile', program],
                                cwd=directory, stdin=stdin, env={**os.environ, 'GOMAXPROCS': '1'},
                                capture_output=True, timeout=180)
    if result.returncode != case.status:
        raise RuntimeError(f'{program} exited {result.returncode}: {result.stderr[-1000:]!r}')
    bp.check_outcome(case, result.returncode, result.stdout, str(program))
    instructions = parse_cachegrind(profile)['instructions']
    if instructions <= 0:
        raise ValueError(f'{program}: missing instruction count')
    return instructions


def measure(root, manifest, size, samples):
    if not manifest['complete'] or not manifest['workloads']:
        raise ValueError('Run validation to completion before measuring')
    keys = (*bp.NATIVE, 'zig') if manifest['system']['zig_available'] else bp.NATIVE
    rows = {}
    for name, entry in manifest['workloads'].items():
        if name not in bp.WORKLOADS:
            raise ValueError(f'Unsupported workload: {name}')
        case = next(c for c in bp.GENERATORS[name]() if c.name == size)
        if case.files or case.args or case.metadata() != manifest['inputs'][name][size]:
            raise ValueError(f'{name}: expected the validated stdin-only case')
        base = root.resolve() / name
        artifacts = bp.artifact_inventory(base, keys)
        if any(artifacts[k] != entry['artifacts'][k] for k in keys):
            raise ValueError(f'{name}: native artifact changed since validation')
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            (work / 'input').write_bytes(case.data)
            rows[name] = {}
            for key in keys:
                program = bp.artifact(base, key)
                values = [count(program, case, work) for _ in range(samples)]
                rows[name][key] = {'instructions': values, 'median': statistics.median(values),
                                   'sha256': artifacts[key]['sha256']}
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--size', choices=bp.SIZES, default='medium')
    parser.add_argument('--samples', type=int, choices=range(1, 10), default=3)
    args = parser.parse_args()
    data = (args.directory / 'validation.json').read_bytes()
    version = subprocess.check_output(['valgrind', '--version'], text=True).strip()
    rows = measure(args.directory, json.loads(data), args.size, args.samples)
    print(json.dumps({'validation_sha256': bp.digest(data), 'valgrind': version, 'size': args.size,
                      'GOMAXPROCS': 1, 'workloads': rows}, indent=2))


if __name__ == '__main__':
    main()

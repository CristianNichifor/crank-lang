"""Measure the shared native hash-mix and split-once ports on Linux x86-64."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_programs as programs
from scripts.ci_competitor_summary import COVERAGE, paired, require_complete

WORKLOADS = ('hash-mix', 'split-once')
RUNNERS = ('unified-release', 'c', 'blood', 'goose')


def build_commands(dest, blood, goose, name):
    source = programs.ROOT / 'benchmarks/programs' / name
    module = 'crank_' + name.replace('-', '_') + '.main'

    def output(key):
        return str(programs.artifact(dest, key))

    return {
        'unified-release': [sys.executable, str(programs.ROOT / 'crank'), 'build', str(source / 'main.crk'),
                            '--target', 'native', '--release', '-o', str(dest / 'unified-release')],
        'c': ['clang', '-std=c11', '-O3', '-Wall', '-Wextra', str(source / 'main.c'), '-o', output('c')],
        'blood': [blood, 'build', '--release', module, '-o', output('blood')],
        'goose': [goose, 'build', '--cc', 'clang', '-o', output('goose'), str(source / 'main.goose')],
    }


def prepare(dest, name, cases, blood, goose):
    source = dest / 'source'
    shutil.copytree(programs.ROOT / 'benchmarks/programs' / name, source)
    commands = build_commands(dest, blood, goose, name)
    for key, command in commands.items():
        (dest / key).mkdir()
        print(f'Building {name}/{key}', flush=True)
        subprocess.run(command, cwd=source if key == 'blood' else programs.ROOT, check=True, timeout=180)
    checks = {case.name: {key: programs.execute(dest, key, case, {})[0] for key in RUNNERS}
              for case in cases}
    return {'commands': commands, 'inputs': {case.name: case.metadata() for case in cases},
            'checks': checks, 'artifacts': programs.artifact_inventory(dest, commands)}


def measure(dest, name, cases):
    results = {}
    for case in cases:
        if case.name not in programs.SIZES:
            continue
        samples = {key: [] for key in RUNNERS}
        rounds = programs.NATIVE_ROUNDS[case.name]
        for order in programs.round_orders(RUNNERS, rounds, f'{programs.SEED}/{name}/{case.name}/unified-release'):
            for key in order:
                _, metrics = programs.execute(dest, key, case, {})
                samples[key].append(metrics['process_ms'])
        results[case.name] = {key: programs.summarize(values) for key, values in samples.items()}
    return results


def markdown(name, report):
    lines = [f'## Native {name}', '',
             f"All {len(report['checks'])} cases passed for each program. Timings include process startup.",
             'Ratios compare each round with C. Brackets give the middle half of the ratios.', '',
             '| Input | Program | Rounds | Median ms | Time / C | Executable bytes |',
             '| --- | --- | ---: | ---: | ---: | ---: |']
    for size, runs in report['runtime'].items():
        for key, run in runs.items():
            samples = run['samples_ms']
            ratio = paired(samples, runs['c']['samples_ms'])
            lines.append(f"| {size} | {key} | {len(samples)} | {run['median_ms']:.3f} | {ratio} | "
                         f"{report['artifacts'][key]['bytes']} |")
    return '\n'.join(lines) + '\n'


def compare(root, blood, goose):
    cases = {name: programs.GENERATORS[name]() for name in WORKLOADS}
    # Validate both workloads, including untimed cases, before timing either.
    entries = {name: prepare(root / name, name, inputs, blood, goose) for name, inputs in cases.items()}
    for name, entry in entries.items():
        entry['runtime'] = measure(root / name, name, cases[name])
    return {'commit': os.environ.get('GITHUB_SHA'), 'machine': platform.machine(), 'workloads': entries}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--require-complete', action='store_true', help='Require both native workloads and all PR timings')
    parser.add_argument('--blood', default=os.environ.get('CRANK_BLOOD'))
    parser.add_argument('--goose', default=os.environ.get('CRANK_GOOSE'))
    args = parser.parse_args()
    if not args.blood or not args.goose:
        parser.error('specify --blood and --goose or set CRANK_BLOOD and CRANK_GOOSE')
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        report = compare(Path(folder).resolve(), str(Path(args.blood).resolve()), str(Path(args.goose).resolve()))
    (args.output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    if args.require_complete:
        try:
            require_complete(report, native_ports=True)
        except ValueError as error:
            (args.output / 'summary.md').write_text(f'## Incomplete native measurements\n\n{error}\n')
            raise SystemExit(str(error))
    summary = '\n'.join([COVERAGE, '', *(markdown(name, entry) for name, entry in report['workloads'].items())])
    (args.output / 'summary.md').write_text(summary)
    print(summary)


if __name__ == '__main__':
    main()

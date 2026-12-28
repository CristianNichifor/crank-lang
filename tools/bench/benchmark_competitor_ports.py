"""Measure the shared native hash-mix port on Linux x86-64."""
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

PORT = programs.ROOT / 'benchmarks/programs/hash-mix'
RUNNERS = ('unified-release', 'c', 'blood', 'goose')


def build_commands(dest, blood, goose):
    def output(key):
        return str(programs.artifact(dest, key))

    return {
        'unified-release': [sys.executable, str(programs.ROOT / 'crank'), 'build', str(PORT / 'main.crk'),
                            '--target', 'native', '--release', '-o', str(dest / 'unified-release')],
        'c': ['clang', '-std=c11', '-O3', '-Wall', '-Wextra', str(PORT / 'main.c'), '-o', output('c')],
        'blood': [blood, 'build', '--release', 'crank_hash_mix.main', '-o', output('blood')],
        'goose': [goose, 'build', '--cc', 'clang', '-o', output('goose'), str(PORT / 'main.goose')],
    }


def compare(dest, cases):
    # Check every executable, including its rejection cases, before timing any of them.
    for case in cases:
        for runner in RUNNERS:
            programs.execute(dest, runner, case, {})
    results = {}
    for case in cases:
        if case.name not in programs.SIZES:
            continue
        samples = {key: [] for key in RUNNERS}
        rounds = programs.NATIVE_ROUNDS[case.name]
        for order in programs.round_orders(RUNNERS, rounds, f'{programs.SEED}/hash-mix/{case.name}/unified-release'):
            for key in order:
                _, metrics = programs.execute(dest, key, case, {})
                samples[key].append(metrics['process_ms'])
        results[case.name] = {key: programs.summarize(values) for key, values in samples.items()}
    return results


def markdown(report):
    lines = ['## Native hash-mix', '', COVERAGE, '',
             f"All {len(report['cases'])} cases passed for each program. Timings include process startup.",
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--require-complete', action='store_true', help='Require all PR hash-mix timings')
    parser.add_argument('--blood', default=os.environ.get('CRANK_BLOOD'))
    parser.add_argument('--goose', default=os.environ.get('CRANK_GOOSE'))
    args = parser.parse_args()
    if not args.blood or not args.goose:
        parser.error('specify --blood and --goose or set CRANK_BLOOD and CRANK_GOOSE')
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        dest = Path(folder).resolve()
        source = dest / 'source'
        shutil.copytree(PORT, source)
        commands = build_commands(dest, str(Path(args.blood).resolve()), str(Path(args.goose).resolve()))
        for key, command in commands.items():
            (dest / key).mkdir()
            print(f'Building {key}', flush=True)
            subprocess.run(command, cwd=source if key == 'blood' else programs.ROOT, check=True, timeout=180)
        cases = programs.hash_mix()
        report = {'commit': os.environ.get('GITHUB_SHA'), 'machine': platform.machine(),
                  'commands': commands, 'cases': [case.name for case in cases],
                  'artifacts': programs.artifact_inventory(dest, commands), 'runtime': compare(dest, cases)}
        (args.output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
        if args.require_complete:
            try:
                require_complete(report, hash_mix=True)
            except ValueError as error:
                (args.output / 'summary.md').write_text(f'## Incomplete hash-mix measurements\n\n{error}\n')
                raise SystemExit(str(error))
        (args.output / 'summary.md').write_text(markdown(report))
        print(markdown(report))


if __name__ == '__main__':
    main()

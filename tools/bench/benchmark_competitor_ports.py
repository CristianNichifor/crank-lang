"""Run hash-mix and split-once with all seven native and both Wasm engines."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import ci_competitor_summary as summary
from tools.bench import benchmark_programs as programs

WORKLOADS = ('hash-mix', 'split-once')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--require-complete', action='store_true', help='Require all CI cases and timing rounds')
    parser.add_argument('--blood', default=os.environ.get('CRANK_BLOOD'))
    parser.add_argument('--goose', default=os.environ.get('CRANK_GOOSE'))
    args = parser.parse_args()
    if not args.blood or not args.goose:
        parser.error('specify --blood and --goose or set CRANK_BLOOD and CRANK_GOOSE')
    if not shutil.which('zig'):
        parser.error('zig is required for the seven-language comparison')

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    blood = str(Path(args.blood).resolve())
    goose = str(Path(args.goose).resolve())
    # Both workloads must pass all oracle cases before either is timed.
    for phase in ('validate', 'measure'):
        programs.run(phase, output, 5, WORKLOADS, blood=blood, goose=goose)

    report = json.loads((output / 'report.json').read_text())
    path = output / 'summary.md'
    if args.require_complete:
        try:
            summary.require_complete(report, expected_programs=WORKLOADS)
        except ValueError as error:
            path.write_text(f'## Incomplete measurements\n\n{error}\n')
            raise SystemExit(str(error))
    markdown = '\n'.join(summary.programs(report))
    path.write_text(markdown)
    print(markdown)


if __name__ == '__main__':
    main()

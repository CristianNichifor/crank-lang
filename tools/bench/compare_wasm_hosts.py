"""Compare large Direct and Clang guest timings from one or two Wasm application artifacts."""
import argparse
import json
import math
from pathlib import Path
import re
from statistics import median

from tools.bench import profile_wasm_applications as profile


TARGETS = ('sort', 'split-once', 'log-summary', 'group-by')
HOSTS = {'x86_64': 'x64', 'aarch64': 'arm64'}


def read_artifact(folder):
    # The workflow writes git rev-parse HEAD, Python and Node versions,
    # toolchain information, uname and lscpu to host.txt in that order.
    lines = (folder / 'host.txt').read_text(encoding='utf-8').splitlines()
    architectures = [line.partition(':')[2].strip() for line in lines if line.startswith('Architecture:')]
    if (len(lines) < 3 or not re.fullmatch('[0-9a-f]{40}', lines[0])
            or not re.fullmatch(r'v\d+\.\d+\.\d+', lines[2])
            or len(architectures) != 1 or architectures[0] not in HOSTS):
        raise ValueError(f'{folder}: missing or unsupported host metadata')
    report = json.loads((folder / 'profiles.json').read_text(encoding='utf-8'))
    profile.validate(report)
    if report.get('first_engine') != [profile.ENGINES[i % 2] for i in range(profile.PAIRS)]:
        raise ValueError(f'{folder}: expected alternating Direct and Clang pairs')
    flags = report.get('node_flags')
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise ValueError(f'{folder}: missing Node flags')
    rows = {}
    for name in TARGETS:
        row = report['workloads'][name]
        for engine in row['engines'].values():
            if (not re.fullmatch('[0-9a-f]{64}', engine['sha256'])
                    or any(isinstance(t, bool) for t in engine['guest_ms'])):
                raise ValueError(f'{folder}/{name}: invalid module or sample')
        if any(isinstance(r, bool) or not math.isfinite(r) or r <= 0 for r in row['guest_ratios']):
            raise ValueError(f'{folder}/{name}: invalid guest ratio')
        rows[name] = row
    return HOSTS[architectures[0]], (lines[0], lines[2], flags), rows


def compare(folders):
    hosts = {}
    reference = None
    for folder in folders:
        arch, settings, rows = read_artifact(folder)
        if arch in hosts:
            raise ValueError(f'{folder}: duplicate {arch} artifact')
        if reference is not None:
            if settings != reference:
                raise ValueError(f'{folder}: revision, Node version or flags differ')
            other = next(iter(hosts.values()))
            for name, row in rows.items():
                if row['input'] != other[name]['input']:
                    raise ValueError(f'{folder}/{name}: different input or oracle')
                for engine, result in row['engines'].items():
                    if result['sha256'] != other[name]['engines'][engine]['sha256']:
                        raise ValueError(f'{folder}/{name}: different {engine} module')
        else:
            reference = settings
        hosts[arch] = rows
    if reference is None:
        raise ValueError('supply at least one artifact')
    lines = ['## Large Wasm guest pairs', '',
             f'Candidate `{reference[0]}`, Node `{reference[1]}`.', '',
             'Each ratio is the median of Direct / Clang guest times paired within a host.',
             'Below 1 favors Direct. PR base instruction counts are excluded.', '']
    for arch in HOSTS.values():
        if arch not in hosts:
            lines.extend([f'Missing {arch} evidence.', ''])
    lines.extend(['| Workload | Host | Direct ms | Clang ms | All pairs | Direct first | Clang first | Direct faster |',
                  '|---|---|---:|---:|---:|---:|---:|---:|'])
    for name in TARGETS:
        for arch in HOSTS.values():
            if arch not in hosts:
                continue
            row = hosts[arch][name]
            direct, clang = (median(row['engines'][key]['guest_ms']) for key in profile.ENGINES)
            ratios = row['guest_ratios']
            lines.append(f'| {name} | {arch} | {direct:.2f} | {clang:.2f} | {median(ratios):.3f} | '
                         f'{median(ratios[::2]):.3f} | {median(ratios[1::2]):.3f} | '
                         f'{sum(r < 1 for r in ratios)}/{len(ratios)} |')
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifacts', nargs='+', type=Path)
    args = parser.parse_args()
    try:
        print(compare(args.artifacts))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()

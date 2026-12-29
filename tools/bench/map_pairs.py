"""Compare two native Crank applications against independent byte oracles, on one Linux runner."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

from applications.kv import oracle
from scripts.bench_cachegrind import CACHES, parse_cachegrind
from tests.test_csv_counts import reference
from tools.bench.benchmark_streaming import ALLOC_BUILD, allocation_totals
from tools.bench.output_adapter import BUILD_FLAGS, code_metrics

ROOT = Path(__file__).resolve().parents[2]

# Exercise the real load, replay and compact path without a listener or a timing-dependent client.
DRIVER = '''import "project:items"

fn main(system: Host) -> items.Error!void {
    mut heap = system_allocator()
    mut all = try items.new(mut heap)
    try items.load(mut heap, mut all, system.files)
}
'''

# Count the logical byte runs emitted by CBackend.copy_bytes before short-copy expansion.
# Keep these counters and the allocation header out of both the size and instruction samples.
PROFILE = ALLOC_BUILD.replace('import crank', r"""
runtime = backend.CBackend.runtime_text
emit = backend.CBackend.copy_bytes
def instrument(self, name):
    text = runtime(self, name)
    if name != "c_runtime.h":
        return text
    marker = '    fprintf(f,"uni-alloc-profile '
    if text.count(marker) != 1:
        raise ValueError("update the copy counter for the new allocation profile")
    counts = r'''static unsigned long long pairs_calls, pairs_bytes;
static inline __attribute__((unused)) unsigned long long pairs_count(unsigned long long n) {
    ++pairs_calls;
    pairs_bytes += n;
    return n;
}
'''
    return counts + text.replace(marker, r'''    fprintf(f,"%llu %llu\n", pairs_calls, pairs_bytes);
''' + marker)
def copy_bytes(self, destination, source, count):
    emit(self, destination, source, f"pairs_count({count})")
backend.CBackend.runtime_text = instrument
backend.CBackend.copy_bytes = copy_bytes
import crank""")


@dataclass(frozen=True)
class Case:
    name: str
    data: bytes
    expected: bytes
    args: tuple = ()
    store: bool = False


CUSTOM = (('csv-semicolon-top-16', ';', 16), ('csv-tab-top-512', '\t', 512))


def cases(*, delimiters=False):
    # The two sides of the top-N threshold use a heap and a full sort, respectively.
    data = b''.join(b'"item,%04d",x\r\n' % ((i * 73) % 512) for i in range(4300))
    for top in (16, 512):
        status, expected, errors = reference(data, top=top)
        if status or errors:
            raise ValueError('invalid CSV evidence fixture')
        yield Case(f'csv-top-{top}', data, expected, ('--top', str(top)))

    if delimiters:
        # Keep both separators inside every quoted key. Input translation must
        # preserve the key exactly and the output must still be comma-separated.
        for label, separator, top in CUSTOM:
            record = b'"item,;\t%04d"' + separator.encode() + b'x\r\n'
            rows = b''.join(record % ((i * 73) % 512) for i in range(4300))
            status, expected, errors = reference(rows, delimiter=separator, top=top)
            if status or errors:
                raise ValueError(f'invalid {label} evidence fixture')
            yield Case(label, rows, expected, ('--delimiter', separator, '--top', str(top)))

    held = {b'k%03d' % i: b'"' + b'x' * (i % 31) + b'"' for i in range(400)}
    # Deleting the final entry preserves the order of the surviving keys.
    initial = oracle.store(held) + oracle.record(b'k399', deleted=True) + oracle.record(b'k012', b'false')
    del held[b'k399']
    held[b'k012'] = b'false'
    yield Case('http-compact', initial, oracle.store(held), store=True)


def build(tree, source, output, profile):
    driver = [sys.executable, '-I', '-S', '-c', PROFILE] if profile else [sys.executable, tree / 'crank']
    subprocess.run([*driver, 'build', source, *BUILD_FLAGS, '-o', output], cwd=tree, check=True, timeout=300)
    return output / 'program'


def sample(case, program, folder, *, profile):
    folder.mkdir()
    cwd = folder / 'work'
    cwd.mkdir()
    store = cwd / 'items.kv'
    if case.store:
        store.write_bytes(case.data)
    env = os.environ.copy()
    env.pop('UNI_ALLOC_PROFILE_OUT', None)
    if profile:
        env['UNI_ALLOC_PROFILE_OUT'] = str(folder / 'profile')
        wrapper = []
    else:
        wrapper = ['valgrind', '--tool=cachegrind', '--cache-sim=yes', '--branch-sim=yes', *CACHES,
                   f'--log-file={folder / "valgrind.log"}', f'--cachegrind-out-file={folder / "counts"}']
    run = subprocess.run([*wrapper, program, *case.args], input=b'' if case.store else case.data, cwd=cwd,
                         env=env, capture_output=True, timeout=120)
    if run.returncode or run.stderr or (case.store and run.stdout):
        raise ValueError(f'{case.name} returned {run.returncode}: {run.stderr[:300]!r}')
    if set(cwd.iterdir()) != ({store} if case.store else set()):
        raise ValueError(f'{case.name} left unexpected files')
    actual = store.read_bytes() if case.store else run.stdout
    if actual != case.expected:
        raise ValueError(f'{case.name} output differs from oracle')
    if profile:
        copies, allocation = (folder / 'profile').read_text().splitlines()
        calls, size = map(int, copies.split())
        if calls <= 0 or size <= 0:
            raise ValueError(f'{case.name} missing byte-copy counts')
        return dict(allocation_totals(allocation.split()), copy_calls=calls, copy_bytes=size)
    ir = parse_cachegrind(folder / 'counts')['instructions']
    if ir <= 0:
        raise ValueError(f'{case.name} missing instruction count')
    return {'instructions': ir, 'sha256': hashlib.sha256(actual).hexdigest()}


def base_has_delimiter(program):
    # Older bases advertise only the comma reader. Probe usage outside the
    # measurement and never reinterpret a failed sample as a missing feature.
    usage = subprocess.run([program, '--delimiter'], input=b'', capture_output=True, timeout=30)
    if usage.returncode != 2 or usage.stdout or not usage.stderr.startswith(b'usage: csv_counts '):
        raise ValueError('unexpected csv_counts usage response on base')
    return b'--delimiter' in usage.stderr


def measure(tree, folder, *, base=False):
    folder.mkdir()
    service = folder / 'http_service'
    shutil.copytree(tree / 'applications/http_service', service)
    shutil.copytree(tree / 'applications/kv/log', folder / 'kv/log')
    (service / 'main.crk').write_text(DRIVER)
    rows = {}
    fixtures = None
    for source, store in ((tree / 'applications/csv_counts/main.crk', False), (service / 'main.crk', True)):
        app = source.parent.name
        for profile in (False, True):
            mode = 'profile' if profile else 'release'
            program = build(tree, source, folder / f'{app}-{mode}', profile)
            sizes = {} if profile else dict(code_metrics(program), executable_bytes=program.stat().st_size)
            if fixtures is None:  # The release CSV build is first.
                fixtures = list(cases(delimiters=not base or base_has_delimiter(program)))
            for case in fixtures:
                if case.store == store:
                    row = rows.setdefault(case.name, {})
                    row.update(sizes)
                    row.update(sample(case, program, folder / f'{case.name}-{mode}', profile=profile))
    return rows


def summary(report):
    lines = ['## Borrowed map pairs on native Linux', '',
             'All measured runs matched the CSV or compacted store oracle byte for byte. '
             'HTTP counts include loading and replay. No listener runs.', '',
             'Cachegrind Ir and code size use the release executable. Separate instrumented builds count '
             'Crank allocator requests and logical byte runs at copy_bytes sites. Scalar assignments, '
             'implicit descriptor copies and libc-internal copies are outside that counter.', '',
             '| Workload | Revision | Allocations | Allocated bytes | Copies | Copy bytes | Ir | .text bytes | File bytes |',
             '|---|---|---:|---:|---:|---:|---:|---:|---:|']
    baseline, candidate = report['base']['rows'], report['candidate']['rows']
    unpaired = candidate.keys() - baseline.keys()
    if baseline.keys() - candidate.keys() or (unpaired and unpaired != {name for name, _, _ in CUSTOM}):
        raise ValueError('incomplete paired results')
    for name in candidate:
        for arm in ('base', 'candidate'):
            if arm == 'base' and name not in baseline:
                continue
            row = report[arm]['rows'][name]
            columns = ('allocations', 'bytes_allocated', 'copy_calls', 'copy_bytes', 'instructions',
                       'text_bytes', 'executable_bytes')
            lines.append(f'| {name} | {arm} | ' + ' | '.join(f'{row[k]:,}' for k in columns) + ' |')
    if unpaired:
        lines.extend(['', 'The base CLI predates --delimiter. Custom inputs were checked on the candidate only.'])
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if os.environ.get('GITHUB_ACTIONS') != 'true' or sys.platform != 'linux' or platform.machine() != 'x86_64':
        parser.error('run this comparison on a Linux x64 CI runner')
    report = {'host': platform.platform(), 'flags': BUILD_FLAGS}
    for name in ('clang', 'valgrind'):
        report[name] = subprocess.check_output([name, '--version'], text=True).splitlines()[0]
    with tempfile.TemporaryDirectory() as work:
        for arm, tree in (('base', args.base.resolve()), ('candidate', ROOT)):
            sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=tree, text=True).strip()
            report[arm] = {'sha': sha, 'rows': measure(tree, Path(work) / arm, base=arm == 'base')}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / 'measurements.json').write_text(json.dumps(report, indent=2) + '\n')
    (args.output / 'summary.md').write_text(summary(report))


if __name__ == '__main__':
    main()

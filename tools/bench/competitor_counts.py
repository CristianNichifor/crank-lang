"""Profile already validated native binaries after the separate timing pass.

    python -m tools.bench.competitor_counts outputs/ports > outputs/counts.json
    python -m tools.bench.competitor_counts outputs/ports --resources --require-seven --output-dir outputs/metrics

Cachegrind includes startup and exit. It uses a regular file for stdin to
avoid scheduler-dependent pipe chunking. Go runs with one logical processor
but its runtime can still vary. Resource samples run without Valgrind.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from scripts.bench_cachegrind import CACHES, parse_cachegrind
from tools.bench import benchmark_programs as bp

EVENTS = ('Ir', 'I1mr', 'ILmr', 'Dr', 'D1mr', 'DLmr', 'Dw', 'D1mw', 'DLmw', 'Bc', 'Bcm', 'Bi', 'Bim')


class Unavailable(RuntimeError):
    """The host cannot collect this metric. Incorrect program results still fail."""


@contextmanager
def staged(case, directory, program):
    # Keep profiler output and stdin outside the guest's observable file set.
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        work = Path(folder)
        for name, content in case.files:
            (work / name).write_bytes(content)
        yield work
        if case.final_files is not None:
            files = {path.name: bp.digest(path.read_bytes()) for path in work.iterdir()}
            bp.check_files(case, SimpleNamespace(final_files=files), str(program))


def count(program, case, directory, timeout=180):
    profile, log = directory / 'profile', directory / 'valgrind.log'
    profile.unlink(missing_ok=True)
    log.unlink(missing_ok=True)
    with staged(case, directory, program) as work, (directory / 'input').open('rb') as stdin:
        result = subprocess.run(['valgrind', '--tool=cachegrind', f'--cachegrind-out-file={profile}',
                                 f'--log-file={log}', '--cache-sim=yes', '--branch-sim=yes', *CACHES,
                                 program, *case.args],
                                cwd=work, stdin=stdin, env={**os.environ, 'GOMAXPROCS': '1'},
                                capture_output=True, timeout=timeout)
        if result.returncode != case.status:
            detail = log.read_text(errors='replace') if log.exists() else ''
            # Startup failures can occur before Valgrind opens its log. Never
            # interpret an ordinary program's diagnostic as an unsupported ISA.
            if not detail and not profile.exists() and result.stderr.startswith(b'valgrind:'):
                detail = result.stderr.decode(errors='replace')
            for line in detail.splitlines():
                diagnostic = ' '.join(line.lower().split())
                if any(marker in diagnostic for marker in (
                        'unrecognised instruction', 'unrecognized instruction', 'unhandled instruction bytes',
                        'valgrind: failed to start tool', 'valgrind: fatal error at startup',
                        'valgrind: unsupported', 'valgrind: debuginfo reader: ensure_valid failed',
                        'vex: the "impossible" happened')):
                    raise Unavailable(line.strip()[:400])
        bp.check_outcome(case, result.returncode, result.stdout, str(program))
        if case.stderr is not None and result.stderr != case.stderr:
            raise ValueError(f'{program}/{case.name}: expected stderr {case.stderr!r}, got {result.stderr[:400]!r}')
    try:
        metrics = parse_cachegrind(profile)
    except FileNotFoundError as error:
        raise ValueError(f'{program}: missing Cachegrind profile') from error
    if metrics['instructions'] <= 0:
        raise ValueError(f'{program}: missing instruction count')
    raw = metrics['raw']
    if any(key not in raw or raw[key] < 0 for key in EVENTS) or raw['Ir'] != metrics['instructions']:
        raise ValueError(f'{program}: missing or invalid Cachegrind events')
    return metrics


# Count calls separately. Timing a traced process would charge tracing overhead to the port.
KV_CALLS = ('read', 'pread64', 'write', 'writev', 'open', 'openat', 'fsync', 'fdatasync', 'rename', 'renameat',
            'renameat2')


def parse_calls(text):
    counts = dict.fromkeys(KV_CALLS, 0)
    seen = set()
    for line in text.splitlines():
        fields = line.split()
        if not fields or line.startswith('---') or fields == ['calls', 'syscall']:
            continue
        if len(fields) != 2 or not fields[0].isdigit() or fields[1] in seen:
            raise ValueError(f'Invalid syscall summary row: {line}')
        value, name = fields
        if name not in counts and name != 'total':
            raise ValueError(f'Unexpected syscall: {name}')
        seen.add(name)
        counts[name] = int(value)
    total = counts.pop('total', None)
    if not total or total != sum(counts.values()):
        raise ValueError('Missing or inconsistent syscall total')
    return counts


def kv_calls(program, case, directory, timeout):
    log = directory / 'calls'
    log.unlink(missing_ok=True)
    with staged(case, directory, program) as work, (directory / 'input').open('rb') as stdin:
        result = subprocess.run(['strace', '-f', '-qq', '-c', '-U', 'calls,name', '-e', 'trace=' + ','.join(KV_CALLS),
                                 '-o', log, '--', program, *case.args],
                                cwd=work, stdin=stdin, env={**os.environ, 'LC_ALL': 'C', 'GOMAXPROCS': '1'},
                                capture_output=True, timeout=timeout)
        if result.returncode and result.stderr.startswith(b'strace:') and (not log.exists() or not log.stat().st_size):
            raise Unavailable(result.stderr.decode(errors='replace')[:240])
        bp.check_outcome(case, result.returncode, result.stdout, str(program))
        if case.stderr is not None and result.stderr != case.stderr:
            raise ValueError(f'{program}/{case.name}: unexpected stderr {result.stderr[:400]!r}')
    return parse_calls(log.read_text())


def resource_sample(program, case, directory, timeout):
    from tools.bench import competitor_resources

    with staged(case, directory, program) as work:
        try:
            return competitor_resources.measure([program, *case.args], input_path=directory / 'input',
                                                expected_stdout=case.stdout, expected_stderr=case.stderr,
                                                expected_status=case.status, cwd=work, timeout=timeout)
        except RuntimeError as error:
            raise Unavailable(str(error)) from error


def medians(samples):
    return {key: statistics.median(sample[key] for sample in samples) for key in samples[0]}


def collect(action, program, case, directory, samples, timeout):
    try:
        return [action(program, case, directory, timeout) for _ in range(samples)], None
    except subprocess.TimeoutExpired:
        return [], f'{action.__name__} exceeded {timeout}s'
    except (Unavailable, FileNotFoundError) as error:
        return [], str(error) or type(error).__name__


def elf_linkage(program, timeout):
    """Inspect the executable itself. Empty fields require a complete readelf report."""
    if sys.platform != 'linux':
        return {'unavailable': 'Linux ELF inspection only'}
    try:
        result = subprocess.run(['readelf', '-lW', '-dW', program], capture_output=True, text=True,
                                env={**os.environ, 'LC_ALL': 'C'}, timeout=min(timeout, 10))
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as error:
        return {'unavailable': f'readelf: {error}'}
    if result.returncode or result.stderr.strip():
        return {'unavailable': result.stderr.strip()[:240] or f'readelf exited {result.returncode}'}
    text = result.stdout
    interpreters = re.findall(r'\[Requesting program interpreter: (.+)\]', text)
    needed = re.findall(r'\(NEEDED\)\s+Shared library: \[(.+)\]', text)
    dynamic = 'Dynamic section at offset' in text
    if ('Program Headers:' not in text or not re.search(r'^\s*LOAD\s', text, re.M)
            or len(interpreters) > 1 or len(interpreters) != len(re.findall(r'^\s*INTERP\s', text, re.M))
            or len(needed) != text.count('(NEEDED)')
            or (dynamic and '(NULL)' not in text)
            or (not dynamic and (needed or 'There is no dynamic section' not in text))):
        return {'unavailable': 'incomplete or unrecognized readelf output'}
    return {'interpreter': interpreters[0] if interpreters else None, 'needed': needed}


SPLIT_CONTRASTS = (('last-byte', 'first-byte'), ('last-byte', 'miss-33'), ('miss-33', 'miss-135'))


def split_controls():
    """Use the paired trial shapes at the medium workload's 2,048 short lines."""
    from tools.bench.optimization_trials import focused_cases
    names = {name for pair in SPLIT_CONTRASTS for name in pair}
    cases = {case.name: case for case in focused_cases('split-once', repeats=512) if case.name in names}
    if cases.keys() != names or len({len(case.data) for case in cases.values()}) != 1:
        raise ValueError('Expected equal-size split-once controls')
    return cases


def profile(program, case, work, samples, timeout):
    profiles, reason = collect(count, program, case, work, samples, timeout)
    instructions = [p['instructions'] for p in profiles]
    events = [p['raw'] for p in profiles]
    result = dict(instructions=instructions, median=statistics.median(instructions) if events else None,
                  events=events)
    if reason:
        result['unavailable'] = reason
    else:
        result['event_medians'] = medians(events)
    return result


def measure(root, manifest, size, samples, *, trace_kv=False, resources=False, resource_samples=3, require_seven=False, timeout=180):
    if not manifest['complete'] or not manifest['workloads']:
        raise ValueError('Run validation to completion before measuring')
    system = manifest['system']
    keys = bp.native_runners(system.get('tools', {'zig': system.get('zig_available')}))
    if require_seven and len(keys) != 7:
        raise ValueError('Expected seven validated native releases')
    if samples <= 0 or (resources and resource_samples <= 0):
        raise ValueError('A measurement needs at least one sample')
    rows = {}
    for name, entry in manifest['workloads'].items():
        if name not in bp.ALL_WORKLOADS:
            raise ValueError(f'Unsupported workload: {name}')
        sizes = bp.SIZES if resources else (size,)
        cases = {case.name: case for case in bp.GENERATORS[name]() if case.name in sizes}
        if any(s not in cases or cases[s].metadata() != manifest['inputs'][name].get(s) for s in sizes):
            raise ValueError(f'{name}: expected the validated case')
        base = root.resolve() / name
        artifacts = bp.artifact_inventory(base, keys)
        if any(artifacts[k] != entry['artifacts'].get(k) for k in keys):
            raise ValueError(f'{name}: native artifact changed since validation')
        rows[name] = {key: dict(artifacts[key], elf_linkage=elf_linkage(bp.artifact(base, key), timeout))
                      for key in keys}
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            for s in sizes:
                case = cases[s]
                (work / 'input').write_bytes(case.data)
                for key, row in rows[name].items():
                    program = bp.artifact(base, key)
                    if resources:
                        values, reason = collect(resource_sample, program, case, work, resource_samples, timeout)
                        result = {'unavailable': reason} if reason else {'samples': values, 'medians': medians(values)}
                        row.setdefault('resources', {})[s] = result
                    if trace_kv and name == 'kv' and s == size:
                        calls, reason = collect(kv_calls, program, case, work, 1, timeout)
                        row['io_calls'] = {'unavailable': reason} if reason else calls[0]
                    if s == size:
                        row.update(profile(program, case, work, samples, timeout))
            if name == 'split-once':
                # One profile per distinct control and sample. Reuse last-byte and
                # miss-33 in both contrasts. Skip an unavailable profiler.
                for label, case in split_controls().items():
                    (work / 'input').write_bytes(case.data)
                    for key, row in rows[name].items():
                        if 'unavailable' in row:
                            continue
                        controls = row.setdefault('split_controls', {})
                        controls[label] = {'input': case.metadata(),
                                           **profile(bp.artifact(base, key), case, work, samples, min(timeout, 10))}
    return rows


# Sum related counters within each run before taking the median.
CACHE_COLUMNS = {
    'Ir': ('Ir',),
    'D1 misses': ('D1mr', 'D1mw'),
    'Last-level misses': ('ILmr', 'DLmr', 'DLmw'),
    'Branch misses': ('Bcm', 'Bim'),
    'I1 misses': ('I1mr',),
    'Data reads': ('Dr',),
    'Data writes': ('Dw',),
    'Conditional branches': ('Bc',),
    'Indirect branches': ('Bi',),
}


def summary(report):
    system = report['system']
    rows = [row for entries in report['workloads'].values() for row in entries.values()]
    profiled = sum('unavailable' not in row for row in rows)
    lines = ['## Native release metrics', '',
             f"Revision `{system.get('git_head', 'unknown')}` on {system.get('platform', 'unknown')} "
             f"({system.get('cpu', 'unknown CPU')}).",
             'Separate whole-process runs with regular-file input and GOMAXPROCS=1. '
             'Cachegrind and resource values are medians. Raw samples are in metrics.json.', '',
             f"### Cachegrind · {report['size']} · {report['samples']} sample(s)", '',
             f'{profiled}/{len(rows)} program and release combinations measured. '
             'Ir counts user-space instructions including startup and exit. It excludes kernel work and '
             'does not measure elapsed time. Cache and branch events are simulated.', '',
             '| Program | Release | ' + ' | '.join(CACHE_COLUMNS) + ' |',
             '|---|---|' + '---:|' * len(CACHE_COLUMNS)]
    unavailable = []
    for name, entries in report['workloads'].items():
        for key, row in entries.items():
            prefix = f'| {name} | {key} |'
            if 'unavailable' in row:
                unavailable.append(f"{name}/{key} Cachegrind — {row['unavailable']}")
                lines.append(prefix + ' unavailable |' + ' — |' * (len(CACHE_COLUMNS) - 1))
            else:
                values = [statistics.median(sum(sample[key] for key in keys) for sample in row['events'])
                          for keys in CACHE_COLUMNS.values()]
                lines.append(prefix + ''.join(f' {value:,} |' for value in values))
    split = report['workloads'].get('split-once', {})
    sizes = {cell['input']['bytes'] for row in split.values() for cell in row.get('split_controls', {}).values()}
    if sizes:
        if len(sizes) != 1:
            raise ValueError('Split-once control sizes differ')
        size = sizes.pop()
        lines.extend(['', '### Split-once at equal input size', '',
                      'Differences of whole-process median Ir. Positive means the first input executed more '
                      f'instructions. Each input has {size:,} bytes. Ports can combine scanning and summing, '
                      'so these differences cannot isolate a single operation.', '',
                      '| Release | Search (last-byte − first-byte) | Match and checksum (last-byte − miss-33) | '
                      'Iteration (miss-33 − miss-135) |', '|---|---:|---:|---:|'])
        for key, row in split.items():
            controls = row.get('split_controls', {})
            for label, data in controls.items():
                if 'unavailable' in data:
                    unavailable.append(f"split-once/{key}/{label} Cachegrind — {data['unavailable']}")
            values = {label: data['median'] for label, data in controls.items() if data['median'] is not None}
            cells = [f'{values[a] - values[b]:+,}' if a in values and b in values else '—'
                     for a, b in SPLIT_CONTRASTS]
            lines.append(f"| {key} | " + ' | '.join(cells) + ' |')
    lines.extend(['', '### Linux ELF linkage', '',
                  'readelf reports the requested interpreter and direct library dependencies. '
                  'None means the entry was absent. Runtime loading can add other libraries.', '',
                  '| Program | Release | Interpreter | DT_NEEDED |', '|---|---|---|---|'])
    for name, entries in report['workloads'].items():
        for key, row in entries.items():
            linkage = row.get('elf_linkage', {'unavailable': 'linkage not recorded'})
            if 'unavailable' in linkage:
                unavailable.append(f"{name}/{key} ELF linkage — {linkage['unavailable']}")
                lines.append(f'| {name} | {key} | unavailable | — |')
            else:
                interpreter = linkage['interpreter'] or 'None'
                libraries = ', '.join(linkage['needed']) or 'None'
                lines.append(f'| {name} | {key} | {interpreter} | {libraries} |')
    if report['resource_samples']:
        lines.extend(['', f"### Native resources · {report['resource_samples']} sample(s) per size", '',
                      'Runs without Valgrind. I/O blocks include captured output and depend on kernel caching.', '',
                      '| Program | Release | Size | Peak KiB | User µs | System µs | Minor faults | Major faults | '
                      'Voluntary switches | Involuntary switches | Blocks in | Blocks out |',
                      '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|'])
        fields = ('peak_rss_kib', 'user_cpu_us', 'system_cpu_us', 'minor_page_faults', 'major_page_faults',
                  'voluntary_context_switches', 'involuntary_context_switches', 'input_blocks', 'output_blocks')
        for name, entries in report['workloads'].items():
            for key, row in entries.items():
                for size in bp.SIZES:
                    data = row.get('resources', {}).get(size, {'unavailable': 'missing resource sample'})
                    prefix = f'| {name} | {key} | {size} |'
                    if 'unavailable' in data:
                        unavailable.append(f"{name}/{key}/{size} resources — {data['unavailable']}")
                        lines.append(prefix + ' unavailable |' + ' — |' * (len(fields) - 1))
                    else:
                        lines.append(prefix + ''.join(f" {data['medians'][k]:,} |" for k in fields))
    kv = report['workloads'].get('kv', {})
    if any('io_calls' in row for row in kv.values()):
        lines.extend(['', f"### KV batch · {report['size']} · selected I/O calls", '',
                      'Each release receives the same batch in one invocation. The oracle checks output and final '
                      'store bytes. A separate strace run counts selected calls across startup, standard streams '
                      'and all threads, including failed calls. These totals cannot identify the synced file, '
                      'establish crash durability or explain elapsed time on their own.', '',
                      '| Release | ' + ' | '.join(KV_CALLS) + ' |', '|---|' + '---:|' * len(KV_CALLS)])
        for key, row in kv.items():
            calls = row.get('io_calls', {'unavailable': 'missing syscall sample'})
            if 'unavailable' in calls:
                unavailable.append(f"kv/{key} syscall counts — {calls['unavailable']}")
                lines.append(f'| {key} | unavailable |' + ' — |' * (len(KV_CALLS) - 1))
            else:
                lines.append(f'| {key} | ' + ' | '.join(f'{calls[k]:,}' for k in KV_CALLS) + ' |')
    if unavailable:
        lines.extend(['', '### Unavailable measurements', '', *(f'- {item}' for item in unavailable)])
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--size', choices=bp.SIZES, default='medium', help='Cachegrind input size')
    parser.add_argument('--samples', type=int, choices=range(1, 10), default=3)
    parser.add_argument('--trace-kv', action='store_true', help='Count KV I/O calls at the Cachegrind input size')
    parser.add_argument('--resources', action='store_true', help='Collect separate native wait4 samples for all sizes')
    parser.add_argument('--resource-samples', type=int, choices=range(1, 10), default=3)
    parser.add_argument('--timeout', type=int, default=180, help='Seconds per invocation')
    parser.add_argument('--require-seven', action='store_true', help='Require all seven validated release artifacts')
    parser.add_argument('--output-dir', type=Path, help='Write metrics.json and summary.md instead of printing JSON')
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('--timeout must be positive')
    data = (args.directory / 'validation.json').read_bytes()
    manifest = json.loads(data)
    try:
        version = subprocess.check_output(['valgrind', '--version'], text=True, timeout=10).strip()
    except (OSError, subprocess.SubprocessError):
        version = None
    rows = measure(args.directory, manifest, args.size, args.samples, trace_kv=args.trace_kv,
                   resources=args.resources,
                   resource_samples=args.resource_samples, require_seven=args.require_seven, timeout=args.timeout)
    sizes = bp.SIZES if args.resources else (args.size,)
    inputs = {name: {s: manifest['inputs'][name][s] for s in sizes} for name in rows}
    report = {'validation_sha256': bp.digest(data), 'system': manifest['system'], 'valgrind': version,
              'inputs': inputs, 'timeout_seconds': args.timeout,
              'cache_model': CACHES, 'size': args.size, 'samples': args.samples, 'GOMAXPROCS': 1,
              'resource_samples': args.resource_samples if args.resources else 0, 'workloads': rows}
    if args.resources:
        from tools.bench import competitor_resources
        report['resource_method'] = competitor_resources.METHOD
    if args.output_dir is None:
        print(json.dumps(report, indent=2))
    else:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        bp.write_json(args.output_dir / 'metrics.json', report)
        (args.output_dir / 'summary.md').write_text(summary(report), encoding='utf-8')


if __name__ == '__main__':
    main()

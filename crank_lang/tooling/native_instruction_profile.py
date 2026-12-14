#!/usr/bin/env python3
"""Count user-space instructions of one native program run (perf_event_open).

    python3 crank_lang/tooling/native_instruction_profile.py PROGRAM [--input FILE] [--functions] [--json]

Counts instructions, branches, branch-misses and minor page faults of PROGRAM
reading FILE on stdin, user space only, from its exec to its exit. The counter
is tools/icount.c, compiled on demand into outputs/native-profile/. Instruction
counts of a fixed input barely move between runs (startup and the dynamic
loader add a little jitter), so they can gate a change; branch-misses depend on
the machine and are informational.

--functions adds a per-function breakdown from perf record -e instructions:u
and perf report, when the perf tool is installed.

Without perf, function_shares() samples instruction pointers itself
(tools/isample.c: perf_event_open, sample every ~4M user-space instructions or
a tenth of a short run, re-run up to SAMPLE_MAX_RUNS times for about
SAMPLE_TARGET samples) and attributes them through the ELF symbol tables
(nm). gap_rows() maps Crank functions to the C port's (GAP_FUNCTIONS) and
scales each group's share by the exact instruction count. A share's
binomial standard error is sqrt(p(1-p)/samples): about 1.5 points at 1000
samples. "throttled" counts kernel throttling (perf_event_max_sample_rate);
where it is non-zero, some samples were dropped.

perf_event_open needs a hardware PMU and kernel.perf_event_paranoid <= 2
(user-space counting of one's own child). Containers and many virtual machines
refuse it; available() then reports the reason instead of raising.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'tools' / 'icount.c'
CACHE = ROOT / 'outputs' / 'native-profile'
EVENTS = ('instructions', 'branches', 'branch-misses', 'minor-faults')
UNAVAILABLE = 125


class Unavailable(RuntimeError):
    """perf_event_open (or a compiler for the counter) is not usable here."""


def _built(source, name):
    """Path of a compiled tool, built when its source changed.

    Processes may build it at the same time, so each links under a name of its
    own and renames the finished, executable file into place.
    """
    binary = CACHE / f'{name}-{hashlib.sha256(source.read_bytes()).hexdigest()[:16]}'
    if os.access(binary, os.X_OK):
        return binary
    compiler = shutil.which('cc') or shutil.which('clang') or shutil.which('gcc')
    if not compiler:
        raise Unavailable(f'no C compiler to build tools/{source.name}')
    CACHE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f'{name}-', dir=CACHE) as scratch:
        partial = Path(scratch) / name
        done = subprocess.run([compiler, '-O2', '-o', str(partial), str(source)], capture_output=True, text=True)
        if done.returncode:
            raise Unavailable(f'cannot build tools/{source.name}: {done.stderr.strip()[-300:]}')
        partial.chmod(0o755)
        partial.replace(binary)
    return binary


def helper():
    """Path of the compiled counter, building it when the source changed."""
    return _built(SOURCE, 'icount')


def parse(text):
    """Counter lines -> {event: int}; events the kernel refused are left out."""
    counts = {}
    for line in text.splitlines():
        name, _, value = line.strip().partition(' ')
        if not name:
            continue
        if name == 'error':
            raise Unavailable(value)
        if value.isdigit():
            counts[name] = int(value)
    if 'instructions' not in counts:
        raise Unavailable('no instruction count in the counter output')
    return counts


@contextmanager
def stdin_file(data):
    """DATA as a file to read from. A pipe gives a program as much as its writer has written, so the
    number of reads, and with it the instruction count, would change from run to run."""
    with tempfile.TemporaryFile() as stream:
        stream.write(data)
        stream.seek(0)
        yield stream


def count(program, data=b'', args=(), timeout=300, cwd=None):
    """Run PROGRAM once with DATA on stdin: {'status', 'stdout', <event>: int, ...}."""
    binary = helper()
    with tempfile.TemporaryDirectory(prefix='icount-') as tmp, stdin_file(data) as stdin:
        out = Path(tmp) / 'counts'
        run = subprocess.run([str(binary), str(out), str(Path(program).resolve()), *map(str, args)],
                             stdin=stdin, capture_output=True, timeout=timeout, cwd=cwd)
        text = out.read_text() if out.exists() else ''
    if run.returncode == UNAVAILABLE and text.startswith('error'):
        parse(text)
    counts = parse(text)
    return {'status': run.returncode, 'stdout': run.stdout, **counts}


_AVAILABLE = None


def available():
    """(True, '') when counting works here, else (False, reason). Cached per process."""
    global _AVAILABLE
    if _AVAILABLE is None:
        try:
            probe = shutil.which('true') or sys.executable
            count(probe, args=() if probe != sys.executable else ('-c', 'pass'), timeout=60)
            _AVAILABLE = (True, '')
        except (Unavailable, OSError, subprocess.SubprocessError) as error:
            _AVAILABLE = (False, str(error) or type(error).__name__)
    return _AVAILABLE


def parse_report(text, top=20):
    """perf report --stdio lines -> [(percent, symbol)], largest first."""
    rows = []
    for line in text.splitlines():
        fields = line.split()
        if not fields or line.lstrip().startswith('#') or not fields[0].endswith('%'):
            continue
        try:
            percent = float(fields[0][:-1])
        except ValueError:
            continue
        symbol = ' '.join(fields[4:]) if len(fields) > 4 and fields[3] == '[.]' else ' '.join(fields[1:])
        rows.append((percent, symbol))
    rows.sort(key=lambda row: -row[0])
    return rows[:top]


def functions(program, data=b'', args=(), top=20):
    """Per-function share of user-space instructions, or None without perf."""
    perf = shutil.which('perf')
    if not perf:
        return None
    with tempfile.TemporaryDirectory(prefix='icount-perf-') as tmp, stdin_file(data) as stdin:
        record = Path(tmp) / 'perf.data'
        subprocess.run([perf, 'record', '-q', '-e', 'instructions:u', '-o', str(record), '--',
                        str(Path(program).resolve()), *map(str, args)],
                       stdin=stdin, capture_output=True, check=True, timeout=600)
        report = subprocess.run([perf, 'report', '-i', str(record), '--stdio', '--sort', 'symbol'],
                                capture_output=True, text=True, check=True, timeout=600)
    return parse_report(report.stdout, top)


SAMPLER = ROOT / 'tools' / 'isample.c'
SAMPLE_PERIOD = 4000037
SAMPLE_TARGET = 1000
SAMPLE_MAX_RUNS = 50


def sampler():
    """Path of the compiled IP sampler (tools/isample.c), built on demand."""
    return _built(SAMPLER, 'isample')


def parse_samples(text):
    """Sampler output -> (maps [(start, length, pgoff, path)], ips [int], lost, throttled)."""
    maps, ips, lost, throttled = [], [], 0, 0
    for line in text.splitlines():
        kind, _, rest = line.partition(' ')
        if kind == 'ip':
            ips.append(int(rest, 16))
        elif kind == 'map':
            start, length, pgoff, path = rest.split(' ', 3)
            maps.append((int(start, 16), int(length, 16), int(pgoff, 16), path))
        elif kind == 'lost':
            lost = int(rest)
        elif kind == 'throttled':
            throttled = int(rest)
        elif kind == 'error':
            raise Unavailable(rest)
    return maps, ips, lost, throttled


def _load_segments(path):
    """PT_LOAD (offset, vaddr, filesz) of a 64-bit little-endian ELF file, or []."""
    import struct
    try:
        with open(path, 'rb') as handle:
            header = handle.read(64)
            if header[:4] != b'\x7fELF' or header[4] != 2 or header[5] != 1:
                return []
            phoff, = struct.unpack_from('<Q', header, 32)
            phentsize, phnum = struct.unpack_from('<HH', header, 54)
            handle.seek(phoff)
            table = handle.read(phentsize * phnum)
    except OSError:
        return []
    segments = []
    for index in range(phnum):
        kind, _, offset, vaddr, _, filesz = struct.unpack_from('<IIQQQQ', table, index * phentsize)
        if kind == 1:
            segments.append((offset, vaddr, filesz))
    return segments


def parse_nm(text):
    """nm -n -S output -> sorted [(address, size, name)] of code symbols (size 0 when unknown)."""
    symbols = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[2] in 'tTwWiI':
            address, size, name = int(fields[0], 16), int(fields[1], 16), fields[3]
        elif len(fields) == 3 and fields[1] in 'tTwWiI':
            address, size, name = int(fields[0], 16), 0, fields[2]
        else:
            continue
        name = name.split('@')[0]
        symbols[(address, name)] = max(size, symbols.get((address, name), 0))
    return sorted((address, size, name) for (address, name), size in symbols.items())


def _symbols(path):
    nm = shutil.which('nm')
    if not nm:
        return []
    text = ''
    for flags in (['-n', '-S', '--defined-only'], ['-nD', '-S', '--defined-only']):
        text += subprocess.run([nm, *flags, path], capture_output=True, text=True).stdout
    return parse_nm(text)


def attribute(maps, ips, symbols_of=_symbols, segments_of=_load_segments):
    """Sample IPs -> Counter {symbol: samples}.

    The first mapping is the program. Samples in shared objects become
    "symbol@object" when they fall inside a sized symbol and "[object]"
    otherwise (libc and the loader ship without a full symbol table, so the
    nearest exported name would often be wrong)."""
    import bisect
    from collections import Counter
    main = maps[0][3] if maps else ''
    tables = {}
    counts = Counter()
    for ip in ips:
        mapping = next((m for m in maps if m[0] <= ip < m[0] + m[1]), None)
        if mapping is None:
            counts['[unknown]'] += 1
            continue
        start, _, pgoff, path = mapping
        if path not in tables:
            symbols = symbols_of(path) if path.startswith('/') else []
            tables[path] = ([entry[0] for entry in symbols], symbols, segments_of(path))
        addresses, symbols, segments = tables[path]
        offset = ip - start + pgoff
        vaddr = next((offset - seg_offset + seg_vaddr for seg_offset, seg_vaddr, size in segments
                      if seg_offset <= offset < seg_offset + size), offset)
        index = bisect.bisect_right(addresses, vaddr) - 1
        address, size, name = symbols[index] if index >= 0 else (0, 0, '')
        if path != main:
            name = f'{name}@{Path(path).name}' if name and vaddr < address + size else f'[{Path(path).name}]'
        counts[name or '[unknown]'] += 1
    return counts


def sample(program, data=b'', args=(), period=SAMPLE_PERIOD, timeout=300):
    """Sample one run of PROGRAM: {'status', 'stdout', 'samples': Counter, 'lost', 'throttled', 'period'}."""
    binary = sampler()
    with tempfile.TemporaryDirectory(prefix='isample-') as tmp, stdin_file(data) as stdin:
        out = Path(tmp) / 'samples'
        run = subprocess.run([str(binary), str(out), str(period), str(Path(program).resolve()), *map(str, args)],
                             stdin=stdin, capture_output=True, timeout=timeout)
        text = out.read_text() if out.exists() else ''
    maps, ips, lost, throttled = parse_samples(text)
    return {'status': run.returncode, 'stdout': run.stdout, 'samples': attribute(maps, ips), 'lost': lost,
            'throttled': throttled, 'period': period}


def sample_runs(program, data, instructions, target=SAMPLE_TARGET, max_runs=SAMPLE_MAX_RUNS):
    """Pool samples of repeated runs until about TARGET samples: (Counter, note).

    The period (SAMPLE_PERIOD, or a tenth of the run for short programs) is
    large enough to stay under the kernel's sample-rate throttle
    (kernel.perf_event_max_sample_rate, often 4000/s); programs are run again
    with a slightly different period each time, so the sample points do not
    land on the same instructions run after run."""
    from collections import Counter
    period = max(10007, min(SAMPLE_PERIOD, instructions // 10))
    runs = max(1, min(max_runs, -(-target * period // max(instructions, 1))))
    pooled, lost, throttled = Counter(), 0, 0
    for run in range(runs):
        result = sample(program, data, period=period + 2 * run)
        pooled.update(result['samples'])
        lost += result['lost']
        throttled += result['throttled']
    total = sum(pooled.values())
    note = (f'perf_event_open IP sampling, period ~{period}, {runs} run(s), {total} samples, '
            f'lost {lost}, throttled {throttled}')
    return pooled, note


def function_shares(program, data=b'', instructions=0):
    """({symbol: share of user-space instructions}, samples, method); perf when installed, else the sampler."""
    rows = functions(program, data, top=200)
    if rows is not None:
        return {symbol: percent / 100 for percent, symbol in rows}, 0, 'perf record -e instructions:u'
    pooled, note = sample_runs(program, data, instructions)
    total = sum(pooled.values())
    return {symbol: count / total for symbol, count in pooled.items()} if total else {}, total, note



def crank_symbols(ir_json):
    """Emitted C symbol -> Crank function name, from a native build's module.ir.json."""
    program = json.loads(Path(ir_json).read_text())
    if 'c_symbols' in program:
        return {symbol: name for name, symbol in program['c_symbols'].items()}
    # A tree from before c_symbols, which a gate measures as its base.
    functions, names = program['functions'], {}
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))  # run by path, or loaded by a gate that measures another tree
    from crank_lang.backends.c.native_build import internal_function_symbol
    for function in functions:
        symbol = internal_function_symbol(function['value'], function.get('specialization_identity'))
        names[symbol] = function['value']
        names[f'uni_{function["value"]}'] = function['value']
    return names


# Per program: (label, C port symbols, Crank function names), fnmatch patterns,
# first match wins. Samples in shared objects are "libraries"; program
# symbols no group claims are "other program code". The -O3 C ports inline
# most helpers into main, so most programs compare the whole program.
GAP_FUNCTIONS = {
    'binary-trees': (('build', ('build',), ('build', 'bottom_up', 'make')),
                     ('check', ('check',), ('check', 'tree_check'))),
}
DEFAULT_GAP = (('program', ('*',), ('*',)),)
OTHER, LIBRARIES = 'other program code', 'libraries'


def group_shares(shares, groups, side, rename=None):
    """{symbol: share} -> {label: share} with the mapping table (side 1: C port, 2: Crank)."""
    import fnmatch
    totals = {}
    for symbol, share in shares.items():
        name = (rename or {}).get(symbol, symbol)
        if name.startswith('[') or '@' in name:
            label = LIBRARIES
        else:
            label = next((group[0] for group in groups
                          if any(fnmatch.fnmatchcase(name, pattern) for pattern in group[side])), OTHER)
        totals[label] = totals.get(label, 0.0) + share
    return totals


def gap_rows(workload, native, c_port, rename=None):
    """Compare per-function instruction estimates of a native run and its C port.

    native and c_port are (shares, samples, total instructions). Returns rows
    (label, native estimate, C estimate, ratio or None, standard error of the
    native share): estimate = share * exact total."""
    import math
    groups = GAP_FUNCTIONS.get(workload, DEFAULT_GAP)
    ours = group_shares(native[0], groups, 2, rename)
    theirs = group_shares(c_port[0], groups, 1)
    labels = [group[0] for group in groups] + [OTHER, LIBRARIES]
    rows = []
    for label in labels:
        share, c_share = ours.get(label, 0.0), theirs.get(label, 0.0)
        if not share and not c_share:
            continue
        estimate, c_estimate = round(share * native[2]), round(c_share * c_port[2])
        error = math.sqrt(share * (1 - share) / native[1]) if native[1] else 0.0
        rows.append((label, estimate, c_estimate, round(estimate / c_estimate, 3) if c_estimate else None, error))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('program', type=Path)
    parser.add_argument('args', nargs='*', help='program arguments')
    parser.add_argument('--input', type=Path, help='file fed to stdin (default: empty)')
    parser.add_argument('--functions', action='store_true', help='per-function breakdown with perf, if installed')
    parser.add_argument('--json', action='store_true')
    options = parser.parse_args(argv)
    ok, reason = available()
    if not ok:
        print(f'native counts unavailable: {reason}', file=sys.stderr)
        return 2
    data = options.input.read_bytes() if options.input else b''
    result = count(options.program, data, options.args)
    result.pop('stdout')
    if options.functions:
        breakdown = functions(options.program, data, options.args)
        result['functions'] = breakdown if breakdown is not None else 'perf not installed'
    if options.json:
        print(json.dumps(result, indent=2))
    else:
        for key, value in result.items():
            if key == 'functions' and isinstance(value, list):
                print('functions (share of instructions:u):')
                for percent, symbol in value:
                    print(f'  {percent:6.2f}%  {symbol}')
            else:
                print(f'{key:<14} {value}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

#!/usr/bin/env python3
"""Count user-space instructions of one native program run (perf_event_open).

    python3 native_instruction_profile.py PROGRAM [--input FILE] [--functions] [--json]

Counts instructions, branches, branch-misses and minor page faults of PROGRAM
reading FILE on stdin, user space only, from its exec to its exit. The counter
is tools/icount.c, compiled on demand into outputs/native-profile/. Instruction
counts of a fixed input barely move between runs (startup and the dynamic
loader add a little jitter), so they can gate a change; branch-misses depend on
the machine and are informational.

--functions adds a per-function breakdown from perf record -e instructions:u
and perf report, when the perf tool is installed.

perf_event_open needs a hardware PMU and kernel.perf_event_paranoid <= 2
(user-space counting of one's own child). Containers and many virtual machines
refuse it; available() then reports the reason instead of raising.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / 'tools' / 'icount.c'
CACHE = ROOT / 'outputs' / 'native-profile'
EVENTS = ('instructions', 'branches', 'branch-misses', 'minor-faults')
UNAVAILABLE = 125


class Unavailable(RuntimeError):
    """perf_event_open (or a compiler for the counter) is not usable here."""


def helper():
    """Path of the compiled counter, building it when the source changed."""
    source = SOURCE.read_bytes()
    binary = CACHE / f'icount-{hashlib.sha256(source).hexdigest()[:16]}'
    if binary.exists():
        return binary
    compiler = shutil.which('cc') or shutil.which('clang') or shutil.which('gcc')
    if not compiler:
        raise Unavailable('no C compiler to build tools/icount.c')
    CACHE.mkdir(parents=True, exist_ok=True)
    partial = binary.with_suffix('.tmp')
    done = subprocess.run([compiler, '-O2', '-o', str(partial), str(SOURCE)], capture_output=True, text=True)
    if done.returncode:
        raise Unavailable(f'cannot build tools/icount.c: {done.stderr.strip()[-300:]}')
    partial.replace(binary)
    return binary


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


def count(program, data=b'', args=(), timeout=300):
    """Run PROGRAM once with DATA on stdin: {'status', 'stdout', <event>: int, ...}."""
    binary = helper()
    with tempfile.TemporaryDirectory(prefix='icount-') as tmp:
        out = Path(tmp) / 'counts'
        run = subprocess.run([str(binary), str(out), str(Path(program).resolve()), *map(str, args)],
                             input=data, capture_output=True, timeout=timeout)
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
    with tempfile.TemporaryDirectory(prefix='icount-perf-') as tmp:
        record = Path(tmp) / 'perf.data'
        subprocess.run([perf, 'record', '-q', '-e', 'instructions:u', '-o', str(record), '--',
                        str(Path(program).resolve()), *map(str, args)],
                       input=data, capture_output=True, check=True, timeout=600)
        report = subprocess.run([perf, 'report', '-i', str(record), '--stdio', '--sort', 'symbol'],
                                capture_output=True, text=True, check=True, timeout=600)
    return parse_report(report.stdout, top)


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

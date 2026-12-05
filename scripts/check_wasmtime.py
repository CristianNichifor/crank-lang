#!/usr/bin/env python3
"""Untimed standalone-runtime checks against Wasmtime; see docs/PORTABILITY.md."""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import platform
import subprocess
import sys

import wasmtime

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def leb(data, at):
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def memory_limits(path):
    """Decode the module's memory section without executing it: [(initial, maximum or None)]."""
    data = path.read_bytes()
    if data[:8] != b'\0asm\1\0\0\0':
        raise AssertionError('not a version 1 Wasm module')
    at, limits = 8, []
    while at < len(data):
        section = data[at]
        size, at = leb(data, at + 1)
        end = at + size
        if section == 5:
            count, cursor = leb(data, at)
            for _ in range(count):
                flag = data[cursor]
                minimum, cursor = leb(data, cursor + 1)
                maximum = None
                if flag & 1:
                    maximum, cursor = leb(data, cursor)
                limits.append((minimum, maximum))
        at = end
    return limits


class Guest:
    """Small synchronous integer/byte host for this explicit fixture corpus."""
    def __init__(self, path):
        self.store = wasmtime.Store()
        module = wasmtime.Module.from_file(self.store.engine, str(path / 'module.wasm'))
        self.abi = json.loads((path / 'module.json').read_text())
        self.input = b''
        self.offset = 0
        self.output = bytearray()
        self.active = False
        self.consumed = 0
        self.memory_limits = memory_limits(path / 'module.wasm')

        def span(caller, ptr, length):
            memory = caller.get('memory')
            ptr, length = ptr & 0xffffffff, length & 0xffffffff
            if memory is None or ptr + length > memory.data_len(caller):
                raise RuntimeError('invalid host memory range')
            return memory, ptr, length

        def write(caller, ptr, length):
            memory, ptr, length = span(caller, ptr, length)
            self.output.extend(memory.read(caller, ptr, ptr + length))

        def write_bytes(caller, ptr, length):
            write(caller, ptr, length)
            return 0

        def read(caller, ptr, length):
            memory, ptr, length = span(caller, ptr, length)
            chunk = self.input[self.offset:self.offset + min(length, 257)]
            memory.write(caller, chunk, ptr)
            self.offset += len(chunk)
            return len(chunk)

        def integer(caller, value, unsigned):
            if unsigned:
                value &= (1 << 64) - 1
            self.output.extend(str(value).encode('ascii'))

        handlers = {'read': read, 'write': write, 'write_bytes': write_bytes,
                    'integer': integer}
        imports = []
        for item in module.imports:
            if item.module != 'env' or item.name not in handlers:
                raise RuntimeError(f'unhandled import {item.module}.{item.name}')
            imports.append(wasmtime.Func(self.store, item.type, handlers[item.name],
                                         access_caller=True))
        self.instance = wasmtime.Instance(self.store, module, imports)

    def call(self, name='__run', args=(), data=b''):
        if self.active:
            raise RuntimeError('reentrant invocation')
        self.input, self.offset, self.output = data, 0, bytearray()
        self.active = True
        try:
            value = self.instance.exports(self.store)[self.abi[name]['symbol']](self.store, *args)
            return value, bytes(self.output)
        finally:
            self.consumed = self.offset
            self.active = False


TRAP_SOURCE = """module t.trap

export fn at(i: usize) -> i32 {
    let values = [3]i32 { 1, 2, 3 }
    return values[i]
}
export fn ok() -> i32 { return 7 }
"""

SAMPLE = b'entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794\n'
MALFORMED = b'error duplicate-key bytes 41 45\n'
CONFIG_FILES = [('sample.cfg', 0, SAMPLE), ('malformed.cfg', 1, MALFORMED)]
ALLOCATION_FAILED = (1, b'allocation failed\n')

# Exact stdout/status pinned from the reference interpreter when the corpus was written.
GROWABLE = [
    ('examples/storage-collections.uni', b'123\n'),
    ('examples/owning-rows.uni',
     b'rows 3 capacity 4 live 4\npass 1 score 40\npass 2 score 40\nfull, live 0\n'
     b'popped live 4\npopped group cells 3 name 7\nremaining rows 1 capacity 4\n'),
    ('examples/record-destructure.uni',
     b'bytes 4 live 1\nsplit 17 live 0\nfailed, live 0\npair 3 4 99 live 0\n'),
    ('examples/scoped-alias.uni',
     b'scalars 16\nnested 81 live 0\nrows 310 live 0\ndeferred 1007\n'),
    ('examples/text-validate.uni',
     b'len 14 first 72 live 1\neq true false false\nrange error, live 1\nslice rejected, live 1\n'
     b'bytes rejected, live 1\nempty 0 true\nfrom_bytes 2 75\nround trip 14 0 live 1\n'),
    ('examples/map-words.uni',
     b'grow sum 1226 live 0\ncollisions sum 36 live 0\nduplicate, live same true\n'
     b'invalid key, live same true\nowning len 6 live 0\nempty 0\ntoo large\n'),
    ('examples/config-report.uni', CONFIG_FILES),
    ('examples/config-hashed-report.uni', CONFIG_FILES),
]
# A fixed linear-memory ceiling (--wasm-memory-pages). Kept apart from the growable corpus.
BOUNDED = [
    ('examples/bounded-memory.uni', 2, [('__run', 0, b''), ('arena_probe', 7, b''), ('live', 0, b'')]),
]
BOUNDED_OOM = ('examples/config-hashed-report.uni', 6)


def big_config():
    return b''.join(b'k%06d = "v"\n' % i for i in range(40000))


def build(root, source, backend, out, pages=None):
    command = [sys.executable, str(root / 'uni.py'), 'build', str(source),
               '--target', 'wasm', '--wasm-backend', backend, '-o', str(out)]
    if backend == 'clang':
        command.append('--release')
    if pages:
        command += ['--wasm-memory-pages', str(pages)]
    subprocess.run(command, cwd=root, check=True, capture_output=True, timeout=180)
    return command


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check(label, actual, expected):
    if actual != expected:
        raise AssertionError((label, actual, expected))


def git(root, *args):
    return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True, text=True).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler-root', type=Path, default=ROOT)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'outputs/wasmtime-check-v3')
    args = parser.parse_args()
    root, dest = args.compiler_root.resolve(), args.output_dir.resolve()
    if (dest / 'report.json').exists():
        raise SystemExit(f'{dest} already holds evidence; choose a fresh --output-dir')
    sources = sorted(root.glob('*.py')) + sorted((root / 'core').glob('*.uni')) + [root / 'c_runtime.h']
    sources += [root / 'scripts/check_wasmtime.py', root / 'docs/PORTABILITY.md']
    sources += [root / name for name, _ in GROWABLE] + [root / name for name, _, _ in BOUNDED]
    sources += [root / 'examples/config' / name for name, _, _ in CONFIG_FILES]
    sources = sorted(set(sources))
    pins = {str(p.relative_to(root)): sha(p) for p in sources}
    tracked = [str(p.relative_to(root)) for p in sources]
    dirty = git(root, 'status', '--porcelain', '--', *tracked).splitlines()
    head = git(root, 'rev-parse', 'HEAD').strip()
    big = big_config()
    evidence = {'format': 'unified.wasmtime-check.v3',
                'compiler_commit': head,
                'sources_dirty_vs_commit': dirty,
                'wasmtime': importlib.metadata.version('wasmtime'),
                'wasmtime_module': wasmtime.__file__,
                'oom_input': {'bytes': len(big), 'sha256': digest(big)},
                'host': platform.platform(), 'machine': platform.machine(), 'python': sys.version,
                'unsupported': ['floating-point host formatting', 'WASI', 'post-trap recovery',
                                'real ARM64 hardware (deferred to published GitHub Actions)'],
                'sources': pins, 'variants': []}
    config_inputs = [(name, status, out, (root / 'examples/config' / name).read_bytes())
                     for name, status, out in CONFIG_FILES]

    def run_group(group, backend, source, pages, schedule):
        out = dest / backend / group / Path(source).stem
        command = build(root, root / source, backend, out, pages)
        guest = Guest(out)
        # Growable modules declare no maximum; bounded ones declare exactly the requested ceiling.
        wanted = [(pages, pages)] if pages else None
        if pages:
            check((backend, source, 'memory'), guest.memory_limits, wanted)
        else:
            if len(guest.memory_limits) != 1 or guest.memory_limits[0][1] is not None:
                raise AssertionError((backend, source, 'growable maximum', guest.memory_limits))
        calls = []
        for repeat in range(3):  # same instance, three rounds
            for name, data, expected in schedule:
                actual = guest.call(name, data=data)
                check((backend, source, name, repeat), actual, expected)
                record = {'export': name, 'status': actual[0], 'output_sha256': digest(actual[1]),
                          'input_bytes': len(data), 'input_sha256': digest(data),
                          'consumed_bytes': guest.consumed}
                if expected == ALLOCATION_FAILED:
                    # An incomplete read is evidence of a read-phase failure; a complete read
                    # does not show which phase ran out of memory, so none is claimed.
                    record['failed_phase'] = 'read' if guest.consumed < len(data) else 'unknown'
                elif guest.consumed != len(data):
                    raise AssertionError((backend, source, name, repeat, guest.consumed, len(data)))
                calls.append(record)
        evidence['variants'].append({'group': group, 'backend': backend, 'source': source,
                                     'pages': pages, 'memory_limits': guest.memory_limits,
                                     'command': command,
                                     'sha256': sha(out / 'module.wasm'), 'checked_calls': len(calls),
                                     'calls': calls})
        print(f'{group}/{backend}/{Path(source).stem}: {len(calls)} checked calls')

    for backend in ('direct', 'clang'):
        for source, expected in GROWABLE:
            if isinstance(expected, bytes):
                schedule = [('__run', b'', (0, expected))]
            else:
                schedule = [('__run', data, (status, out)) for _, status, out, data in config_inputs]
            run_group('growable', backend, source, None, schedule)
        for source, pages, probes in BOUNDED:
            run_group('bounded', backend, source, pages,
                      [(name, b'', (value, out)) for name, value, out in probes])
        # Language-level allocation failure inside a fixed budget, then recovery on the SAME instance.
        source, pages = BOUNDED_OOM
        small, bad = config_inputs[0][3], config_inputs[1][3]
        run_group('bounded-oom', backend, source, pages,
                  [('__run', small, (0, SAMPLE)), ('__run', big_config(), ALLOCATION_FAILED),
                   ('__run', small, (0, SAMPLE)), ('__run', bad, (1, MALFORMED)),
                   ('__run', small, (0, SAMPLE))])

    # Fresh-instance trap parity: one trapping call per instance; nothing runs after a trap.
    trap_dir = dest / 'trap'
    trap_dir.mkdir(parents=True, exist_ok=True)
    trap_source = trap_dir / 'trap.uni'
    trap_source.write_text(TRAP_SOURCE)
    evidence['trap_source_sha256'] = sha(trap_source)
    for backend in ('direct', 'clang'):
        out = trap_dir / backend
        command = build(root, trap_source, backend, out)
        check((backend, 'ok'), Guest(out).call('ok'), (7, b''))
        check((backend, 'in-bounds'), Guest(out).call('at', (2,)), (3, b''))
        try:
            Guest(out).call('at', (3,))
        except wasmtime.Trap as trap:
            check((backend, 'trap-code'), trap.trap_code, wasmtime.TrapCode.UNREACHABLE)
        else:
            raise AssertionError((backend, 'out-of-bounds index did not trap'))
        evidence['variants'].append({'group': 'trap', 'backend': backend, 'source': 'trap.uni',
                                     'command': command, 'sha256': sha(out / 'module.wasm'),
                                     'checked_calls': 3, 'trap_code': 'UNREACHABLE'})
        print(f'trap/{backend}: 3 checked calls')

    if pins != {str(p.relative_to(root)): sha(p) for p in sources}:
        raise RuntimeError('compiler or fixture sources changed during validation')
    after = {'head': git(root, 'rev-parse', 'HEAD').strip(),
             'dirty': git(root, 'status', '--porcelain', '--', *tracked).splitlines()}
    if after != {'head': head, 'dirty': dirty}:
        raise RuntimeError(f'repository state changed during validation: {after}')
    evidence['post_run_git'] = after
    evidence['post_hashes_verified'] = True
    dest.mkdir(parents=True, exist_ok=True)
    (dest / 'report.json').write_text(json.dumps(evidence, indent=2) + '\n')


if __name__ == '__main__':
    main()

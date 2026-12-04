#!/usr/bin/env python3
"""Untimed standalone-runtime checks; install requirements-portability.txt first."""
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
            self.active = False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler-root', type=Path, default=ROOT)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'outputs/wasmtime-check')
    args = parser.parse_args()
    root, dest = args.compiler_root.resolve(), args.output_dir.resolve()
    sources = sorted(root.glob('*.py')) + sorted((root / 'core').glob('*.uni'))
    sources += [root / 'c_runtime.h']
    cases = [
        ('examples/storage-collections.uni', None, b'123\n'),
        ('examples/owning-rows.uni', None,
         b'rows 3 capacity 4 live 4\npass 1 score 40\npass 2 score 40\nfull, live 0\n'
         b'popped live 4\npopped group cells 3 name 7\nremaining rows 1 capacity 4\n'),
        ('examples/config-report.uni', None, None),
        ('examples/bounded-memory.uni', 2, b''),
    ]
    sources += [root / name for name, _, _ in cases]
    sources += [root / 'examples/config' / name for name in ('sample.cfg', 'malformed.cfg')]
    pins = {str(p.relative_to(root)): sha(p) for p in sources}
    evidence = {'format': 'unified.wasmtime-check.v1', 'wasmtime': importlib.metadata.version('wasmtime'),
                'host': platform.platform(), 'python': sys.version, 'sources': pins, 'variants': []}
    for backend in ('direct', 'clang'):
        for source, pages, expected in cases:
            out = dest / backend / Path(source).stem
            command = [sys.executable, str(root / 'uni.py'), 'build', str(root / source),
                       '--target', 'wasm', '--wasm-backend', backend, '-o', str(out)]
            if backend == 'clang':
                command.append('--release')
            if pages:
                command += ['--wasm-memory-pages', str(pages)]
            subprocess.run(command, cwd=root, check=True, capture_output=True, timeout=180)
            guest = Guest(out)
            checks = 0
            for _ in range(3):
                if expected is None:
                    for filename, status, output in [
                        ('sample.cfg', 0, b'entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794\n'),
                        ('malformed.cfg', 1, b'error duplicate-key bytes 41 45\n'),
                    ]:
                        actual = guest.call(data=(root / 'examples/config' / filename).read_bytes())
                        if actual != (status, output):
                            raise AssertionError((backend, source, filename, actual))
                        checks += 1
                else:
                    actual = guest.call()
                    if actual != (0, expected):
                        raise AssertionError((backend, source, actual))
                    checks += 1
                if pages:
                    for export, expected_value in [('arena_probe', 7), ('live', 0)]:
                        actual = guest.call(export)
                        if actual != (expected_value, b''):
                            raise AssertionError((backend, export, actual))
                        checks += 1
            evidence['variants'].append({'backend': backend, 'source': source, 'command': command,
                                         'sha256': sha(out / 'module.wasm'), 'checked_calls': checks})
            print(f'{backend}/{Path(source).stem}: {checks} checked calls')
    if pins != {str(p.relative_to(root)): sha(p) for p in sources}:
        raise RuntimeError('compiler or fixture sources changed during validation')
    evidence['post_hashes_verified'] = True
    dest.mkdir(parents=True, exist_ok=True)
    (dest / 'report.json').write_text(json.dumps(evidence, indent=2) + '\n')


if __name__ == '__main__':
    main()

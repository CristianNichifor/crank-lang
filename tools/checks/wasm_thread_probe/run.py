#!/usr/bin/env python3
"""Build and exercise an isolated Clang Wasm/Node worker handshake offline."""
import argparse
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUTPUT = ROOT / 'outputs' / 'wave2' / 'wasm-thread-probe'


def run(*args, timeout=30):
    completed = subprocess.run(args, timeout=timeout, text=True, capture_output=True)
    if completed.returncode:
        print(completed.stdout, end='')
        print(completed.stderr, end='')
        completed.check_returncode()
    return completed.stdout


def emit_contribution():
    sys.path.insert(0, str(ROOT))
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.modules import compile_path

    _, checker, diagnostics, _ = compile_path(HERE / 'contribution.crk')
    if diagnostics:
        raise RuntimeError(diagnostics)
    source, _ = CBackend(checker, profile='freestanding').generate()
    path = OUTPUT / 'contribution.c'
    path.write_text(source, encoding='utf-8')
    return str(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wasmtime', help='also run the legacy WASI threads guest with this CLI')
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    versions = '\n'.join(run(command, '--version') for command in
                         ('clang', 'wasm-ld', 'llvm-objdump', 'node'))
    (OUTPUT / 'tool-versions.txt').write_text(versions)
    common = ['--target=wasm32', '-std=c11', '-O2', '-Wall', '-Werror',
              '-ffreestanding', '-nostdlib', '-Wl,--no-entry',
              '-Wl,--initial-memory=262144',
              '-Wl,-z,stack-size=16384', '-Wl,--export=__stack_pointer']
    shared = ['-matomics', '-mbulk-memory', '-Wl,--shared-memory', '-Wl,--import-memory']
    contribution = emit_contribution()
    variants = {
        'scalar': ['-Wl,--export-memory'],
        'threaded': ['-DTHREADED', *shared],
        'crank-scalar': ['-DCRANK_JOB', '-Wl,--export-memory', contribution],
        'crank-threaded': ['-DCRANK_JOB', '-DTHREADED', *shared, contribution],
        'growable': ['-DTHREADED', '-DGROWABLE', *shared],
    }
    for name, flags in variants.items():
        path = OUTPUT / f'{name}.wasm'
        maximum = 393216 if name == 'growable' else 262144
        run('clang', *common, f'-Wl,--max-memory={maximum}', *flags, str(HERE / 'probe.c'), '-o', str(path))
        disassembly = run('llvm-objdump', '-d', str(path))
        path.with_suffix('.disassembly.txt').write_text(disassembly)
        if '-DTHREADED' in flags:
            for opcode in ('i32.atomic.rmw.add', 'i32.atomic.load', 'i32.atomic.store',
                           'i32.atomic.rmw.cmpxchg', 'memory.atomic.wait32', 'memory.atomic.notify'):
                if opcode not in disassembly:
                    raise ValueError(f'Missing {opcode} in {path}')
        elif 'atomic.' in disassembly:
            raise ValueError(f'Unexpected atomic instructions in {path}')
    if args.wasmtime:
        path = OUTPUT / 'wasi.wasm'
        run('clang', *common, '-Wl,--max-memory=262144', *shared, str(HERE / 'wasi.c'), '-o', str(path))
        version = run(args.wasmtime, '--version').strip()
        run(args.wasmtime, '-S', 'threads=y', '-W', 'threads=y', str(path))
        print(f'WASI thread-spawn passed with {version}')
    receipt = run('node', str(HERE / 'host.test.mjs'))
    receipt += run('node', str(HERE / 'browser.test.mjs'))
    (OUTPUT / 'tests.log').write_text(receipt)
    print(receipt, end='')


if __name__ == '__main__':
    main()

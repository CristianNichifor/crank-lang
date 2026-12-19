#!/usr/bin/env python3
"""Build and exercise an isolated Clang Wasm/Node worker handshake offline."""
from pathlib import Path
import subprocess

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


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    versions = '\n'.join(run(command, '--version') for command in
                         ('clang', 'wasm-ld', 'llvm-objdump', 'node'))
    (OUTPUT / 'tool-versions.txt').write_text(versions)
    common = ['--target=wasm32', '-std=c11', '-O2', '-Wall', '-Werror',
              '-ffreestanding', '-nostdlib', '-Wl,--no-entry',
              '-Wl,--initial-memory=262144', '-Wl,--max-memory=262144',
              '-Wl,-z,stack-size=16384', '-Wl,--export=__stack_pointer']
    variants = {
        'scalar': ['-Wl,--export-memory'],
        'threaded': ['-DTHREADED', '-matomics', '-mbulk-memory',
                     '-Wl,--shared-memory', '-Wl,--import-memory'],
    }
    for name, flags in variants.items():
        path = OUTPUT / f'{name}.wasm'
        run('clang', *common, *flags, str(HERE / 'probe.c'), '-o', str(path))
        disassembly = run('llvm-objdump', '-d', str(path))
        path.with_suffix('.disassembly.txt').write_text(disassembly)
        if name == 'threaded':
            for opcode in ('i32.atomic.rmw.add', 'i32.atomic.load', 'i32.atomic.store',
                           'i32.atomic.rmw.cmpxchg', 'memory.atomic.wait32', 'memory.atomic.notify'):
                if opcode not in disassembly:
                    raise ValueError(f'Missing {opcode} in {path}')
        elif 'atomic.' in disassembly:
            raise ValueError(f'Unexpected atomic instructions in {path}')
    receipt = run('node', str(HERE / 'host.test.mjs'))
    receipt += run('node', str(HERE / 'browser.test.mjs'))
    (OUTPUT / 'tests.log').write_text(receipt)
    print(receipt, end='')


if __name__ == '__main__':
    main()

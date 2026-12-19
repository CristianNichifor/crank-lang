#!/usr/bin/env python3
"""Build and exercise an isolated Clang Wasm/Node worker handshake offline."""
import argparse
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUTPUT = ROOT / 'outputs' / 'wave2' / 'wasm-thread-probe'
sys.path.insert(0, str(ROOT))


def run(*args, timeout=30):
    completed = subprocess.run(args, timeout=timeout, text=True, capture_output=True)
    if completed.returncode:
        print(completed.stdout, end='')
        print(completed.stderr, end='')
        completed.check_returncode()
    return completed.stdout


def emit_job(name):
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.modules import compile_path

    _, checker, diagnostics, _ = compile_path(HERE / f'{name}.crk')
    if diagnostics:
        raise RuntimeError(diagnostics)
    source, _ = CBackend(checker, profile='freestanding').generate()
    path = OUTPUT / f'{name}.c'
    path.write_text(source, encoding='utf-8')
    return str(path)


def build_spawn_pair(common, shared):
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.modules import compile_path

    class ProbeBackend(CBackend):
        def runtime_text(self, name):
            text = super().runtime_text(name)
            if name == 'c_runtime.h':
                text += '\n#include "spawn_group.h"\n'
            return text

    _, checker, diagnostics, _ = compile_path(HERE / 'spawn_pair.crk')
    if diagnostics:
        raise RuntimeError(diagnostics)
    source, _ = ProbeBackend(checker).generate()
    if source.count('static void uni_task_run_') != 2 or 'uni_task_group(u_task_group_' not in source:
        raise ValueError('Expected two compiler-emitted task thunks and a group submission')
    path = OUTPUT / 'spawn_pair.c'
    path.write_text(source, encoding='utf-8')
    # Match the hosted backend's warning options for unused runtime functions
    # and the executor local that only the threaded branch consumes.
    for mode, flags in [('scalar', ['-Wl,--export-memory']), ('threaded', ['-DPROBE_TASKS', *shared])]:
        binary = OUTPUT / f'spawn-{mode}.wasm'
        run('clang', *common, '-Wl,--max-memory=262144', '-Wl,--export=uni_run',
            '-Wno-unused-variable', '-Wno-unused-function', '-I', str(HERE), *flags, str(path), '-o', str(binary))
        text = run('llvm-objdump', '-d', str(binary))
        binary.with_suffix('.disassembly.txt').write_text(text)
        if mode == 'threaded' and 'call_indirect' not in text:
            raise ValueError('Missing task thunk invocation')
        if ('atomic.' in text) != (mode == 'threaded'):
            raise ValueError(f'Unexpected atomic instruction selection in {binary}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wasmtime', help='also run the legacy WASI threads guest with this CLI')
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    versions = '\n'.join(run(command, '--version') for command in
                         ('clang', 'wasm-ld', 'llvm-objdump', 'node'))
    (OUTPUT / 'tool-versions.txt').write_text(versions)
    compile_flags = ['--target=wasm32', '-std=c11', '-O2', '-Wall', '-Werror', '-ffreestanding']
    common = [*compile_flags, '-nostdlib', '-Wl,--no-entry',
              '-Wl,--initial-memory=262144',
              '-Wl,-z,stack-size=16384', '-Wl,--export=__stack_pointer']
    atomics = ['-matomics', '-mbulk-memory']
    shared = [*atomics, '-Wl,--shared-memory', '-Wl,--import-memory']
    build_spawn_pair(common, shared)
    contribution = emit_job('contribution')
    left, right = emit_job('left_job'), emit_job('right_job')

    def buffer_jobs(name, features):
        # Both freestanding translation units define the same three libc
        # helpers. Namespace only the second copy, keeping linker checks on.
        obj = OUTPUT / f'{name}-right.o'
        rename = [f'-D{fn}=probe_right_{fn}' for fn in ('memcpy', 'memcmp', 'memset')]
        run('clang', *compile_flags, *features, *rename, '-c', right, '-o', str(obj))
        return ['-DBUFFER_JOBS', left, str(obj)]

    variants = {
        'scalar': ['-Wl,--export-memory'],
        'threaded': ['-DTHREADED', *shared],
        'crank-scalar': ['-DCRANK_JOB', '-Wl,--export-memory', contribution],
        'crank-threaded': ['-DCRANK_JOB', '-DTHREADED', *shared, contribution],
        'buffers-scalar': ['-Wl,--export-memory', *buffer_jobs('scalar', [])],
        'buffers-threaded': ['-DTHREADED', *shared, *buffer_jobs('threaded', atomics)],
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

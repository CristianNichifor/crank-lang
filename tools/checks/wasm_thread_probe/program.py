#!/usr/bin/env python3
"""Compare trusted local Crank task groups on scalar and experimental threaded Wasm."""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from crank_lang.backends.c.wasm_tasks import build as compile_tasks, command
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path


def build(path, output, *, worker_only=False, workers=1):
    _, checker, diagnostics, _ = compile_path(path, target='wasm')
    if diagnostics:
        raise ValueError('\n'.join(f'{d.code} line {d.token.line}: {d.message}' for d in diagnostics))
    compile_tasks(checker, output, worker_only=worker_only, workers=workers)
    for mode in (('threaded',) if worker_only else ('scalar', 'threaded')):
        binary = output / f'spawn-{mode}.wasm'
        threaded = mode == 'threaded'
        text = command('llvm-objdump', '-d', str(binary))
        binary.with_suffix('.disassembly.txt').write_text(text)
        if threaded and 'call_indirect' not in text:
            raise ValueError('missing task thunk invocation')
        if ('atomic.' in text) != threaded:
            raise ValueError(f'unexpected atomic instruction selection in {mode} build')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--run', action='store_true',
                        help='compile and execute only the threaded module once and print its i32 result as JSON')
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory() as directory:
            build(args.source.resolve(), Path(directory), worker_only=args.run)
            print(command('node', str(HERE / 'program.mjs'), directory, 'run' if args.run else 'compare'), end='')
    except (ValueError, Fault, OSError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f'Wasm task probe refused {args.source}: {error}\n')


if __name__ == '__main__':
    main()

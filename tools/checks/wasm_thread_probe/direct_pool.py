#!/usr/bin/env python3
"""Run a trusted Crank task program once on the experimental Direct Wasm pool."""
import argparse
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from crank_lang.backends.direct_wasm import wasm_worker_pool
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path


def check(path):
    _, checker, diagnostics, _ = compile_path(path, target='wasm')
    if diagnostics:
        raise ValueError('\n'.join(f'{d.code} line {d.token.line}: {d.message}' for d in diagnostics))
    return checker


def build(path, workers):
    return wasm_worker_pool.build(check(path), workers=workers)[0]


def run(path, workers=1, timeout_ms=30000):
    return wasm_worker_pool.run(check(path), workers=workers, timeout_ms=timeout_ms)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--timeout-ms', type=int, default=30000)
    args = parser.parse_args()
    try:
        print(run(args.source.resolve(), args.workers, args.timeout_ms), end='')
    except (ValueError, Fault, OSError) as error:
        parser.exit(1, f'Direct Wasm task probe failed: {error}\n')


if __name__ == '__main__':
    main()

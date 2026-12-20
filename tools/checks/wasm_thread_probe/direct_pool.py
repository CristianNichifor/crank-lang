#!/usr/bin/env python3
"""Run a trusted Crank task program once on the private Direct Wasm pool."""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))

from crank_lang.backends.direct_wasm.wasm_worker_pool import DirectTaskBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path


def build(path, workers):
    _, checker, diagnostics, _ = compile_path(path, target='wasm')
    if diagnostics:
        raise ValueError('\n'.join(f'{d.code} line {d.token.line}: {d.message}' for d in diagnostics))
    checker.include_tests = False
    return DirectTaskBackend(checker, workers).generate()[0]


def run(path, workers=1, timeout_ms=30000):
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 30000:
        raise ValueError('--timeout-ms must be between 1 and 30000')
    with tempfile.TemporaryDirectory() as directory:
        binary = Path(directory) / 'direct.wasm'
        binary.write_bytes(build(path, workers))
        try:
            # A synchronous Wasm caller cannot service Node timers. Supervise
            # the entire invocation, including startup and all worker exits.
            result = subprocess.run(['node', HERE / 'direct-run.mjs', binary, str(workers)],
                                    capture_output=True, text=True, timeout=timeout_ms / 1000)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f'Direct Wasm worker invocation exceeded {timeout_ms} ms') from error
        if result.returncode:
            raise ValueError(result.stderr.strip() or f'node exited with {result.returncode}')
        return result.stdout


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

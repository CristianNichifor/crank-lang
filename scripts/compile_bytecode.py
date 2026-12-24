#!/usr/bin/env python3
"""Compile the Python code of a checkout to bytecode once, before starting many short processes from it.

    python3 scripts/compile_bytecode.py [ROOT]

CI checks out sources only and sets PYTHONDONTWRITEBYTECODE, so without this every `crank` process compiles the
compiler's own modules again: about 0.8 s of the 1.1 s that one `crank call` takes. The corpus starts thousands.

The files are the ones Python would write itself, in the ignored __pycache__ folders. They carry the hash of their
source, which Python compares on every import, so an edited or copied module can never run stale bytecode.
"""
import compileall
from pathlib import Path
import py_compile
import sys

FOLDERS = ('crank_lang', 'scripts', 'tools', 'tests')


def compile_bytecode(root):
    """Compile root's Python code; False when a file does not compile."""
    root = Path(root)
    options = {'quiet': 1, 'invalidation_mode': py_compile.PycInvalidationMode.CHECKED_HASH}
    results = [compileall.compile_dir(root / name, workers=0, **options) for name in FOLDERS if (root / name).is_dir()]
    results += [compileall.compile_file(root / 'crank.py', **options)] if (root / 'crank.py').is_file() else []
    return bool(results) and all(results)


if __name__ == '__main__':
    raise SystemExit(0 if compile_bytecode(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]) else 1)

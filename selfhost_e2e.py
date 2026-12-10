#!/usr/bin/env python3
"""End-to-end compile cost: native self-hosted driver vs Python direct Wasm.

    python3 selfhost_e2e.py OUT_DIR [all|build|generate|compare|count]

Builds selfhost/emit-driver.uni (lex -> parse -> check -> emit) with --release
into OUT_DIR, generates OUT_DIR/e2e.uni in the S1 subset (selfhost_s0's
generator plus a main), checks that the native module is byte-identical to
'uni.py build --target wasm --wasm-backend direct', and counts user-space
instructions (native_instruction_profile.py) of both whole processes:
the native driver reading the file on stdin, and python3 uni.py build. The
Python import cost is counted separately (uni.py --help) so both the
whole-process and the compile-only ratio are reported. Every build writes
under OUT_DIR only.
"""
import json, subprocess, sys
from pathlib import Path

W = Path(__file__).resolve().parent
S = Path(sys.argv[1]).resolve()
MODE = sys.argv[2] if len(sys.argv) > 2 else 'all'
DRIVER = S / 'emit-driver' / 'program'
SOURCE = S / 'e2e.uni'


def sh(*args, **kw):
    return subprocess.run(args, check=True, capture_output=True, text=True, cwd=W, **kw).stdout


def build_driver():
    sh(sys.executable, 'uni.py', 'build', 'selfhost/emit-driver.uni', '--release',
       '--target', 'native', '-o', str(S / 'emit-driver'))


def generate():
    # selfhost_s0.py runs on import, so its generator is reached as a command.
    sh(sys.executable, 'selfhost_s0.py', str(S), 'generate')
    SOURCE.write_text((S / 'gen.uni').read_text() + 'fn main() -> i32 {\n    return 0\n}\n')


def python_module():
    out = S / 'python-build'
    sh(sys.executable, 'uni.py', 'build', str(SOURCE), '--target', 'wasm', '--wasm-backend', 'direct', '-o', str(out))
    module = out / 'module.wasm'
    return module.read_bytes() if module.exists() else None


def native_module():
    run = subprocess.run([str(DRIVER)], input=SOURCE.read_bytes(), capture_output=True, timeout=120)
    return run.returncode, run.stdout


def compare():
    status, native = native_module()
    python = python_module()
    result = {'native_exit': status, 'native_bytes': len(native),
              'python_bytes': len(python) if python else None,
              'identical': status == 0 and python is not None and native == python}
    print(json.dumps(result))
    return result


def icount(*cmd, stdin=None):
    # Options first and '--' before the command, so its own flags are not
    # read as the profiler's.
    args = [sys.executable, 'native_instruction_profile.py', '--json']
    if stdin:
        args += ['--input', str(stdin)]
    return json.loads(sh(*args, '--', *cmd))['instructions']


def count():
    counts = {
        'native_driver': icount(str(DRIVER), stdin=SOURCE),
        'python_build': icount(sys.executable, 'uni.py', 'build', str(SOURCE), '--target', 'wasm',
                               '--wasm-backend', 'direct', '-o', str(S / 'python-count')),
        'python_startup': icount(sys.executable, 'uni.py', '--help'),
    }
    counts['python_compile_only'] = counts['python_build'] - counts['python_startup']
    counts['ratio_whole_process'] = counts['python_build'] / counts['native_driver']
    counts['ratio_compile_only'] = counts['python_compile_only'] / counts['native_driver']
    json.dump(counts, open(S / 'e2e-icounts.json', 'w'), indent=1)
    print(json.dumps(counts))


if __name__ == '__main__':
    S.mkdir(parents=True, exist_ok=True)
    if MODE in ('all', 'build'): build_driver()
    if MODE in ('all', 'generate'): generate()
    if MODE in ('all', 'compare'): compare()
    if MODE in ('all', 'count'): count()

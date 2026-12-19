"""Validate the narrow checksum using actual scalar and vector binaries."""
import ctypes
import json
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import build
from crank_lang.frontend.modules import compile_path
from tools.profiling.simd_pricing_probe.run import candidate_prices, coverage, inventory


def cases():
    for seed in (0, 1, 123, 32768, 65532, 65535):
        for rounds in (0, 1, 7, 8, 9, 65, 257, 1024, 65537):
            steps = (1, 3, 7, 11, 23, 71, 4097, 32769)
            yield seed, rounds, sum(i * ((seed + rounds * step) % 65536)
                                    for i, step in enumerate(steps, 1))


def run(*args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True, timeout=60).stdout


def native(source):
    library = source.with_suffix('.so')
    run('clang', '-O2', '-shared', '-fPIC', source, '-o', library)
    narrow = ctypes.CDLL(str(library)).narrow
    narrow.argtypes = [ctypes.c_uint16, ctypes.c_uint32]
    narrow.restype = ctypes.c_uint32
    for seed, rounds, expected in cases():
        actual = narrow(seed, rounds)
        if actual != expected:
            raise ValueError(f'{source}: narrow({seed}, {rounds}) = {actual}, expected {expected}')


def check_codegen(source):
    for target, pattern in [('x86_64-linux-gnu', r'\bpaddw\b'),
                            ('aarch64-linux-gnu', r'\badd\s+v\d+\.8h\b')]:
        obj = source.with_suffix(f'.{target}.o')
        run('clang', '--target=' + target, '-ffreestanding', '-O2', '-c', source, '-o', obj)
        text = run('llvm-objdump', '-d', obj)
        obj.with_suffix('.asm').write_text(text)
        symbol = re.search(r'(?m)^[0-9a-f]+ <narrow>:\n((?:\s*[0-9a-f]+:.*\n)+)', text)
        if symbol is None or not re.search(pattern, symbol[1]):
            raise ValueError(f'No full-width u16 vector add in {obj}')


def main():
    out = ROOT / 'outputs/simd-checksum/narrow'
    out.mkdir(parents=True, exist_ok=True)
    _, checker, diagnostics, _ = compile_path(HERE / 'narrow.crk')
    if diagnostics:
        raise ValueError(diagnostics)
    prices = candidate_prices()
    reports = {}
    modules = []
    for enabled in (False, True):
        mode = 'vector' if enabled else 'scalar'
        code, _ = CBackend(checker, profile='freestanding', experimental_narrow_add=enabled).generate()
        source = out / f'{mode}.c'
        source.write_text(code)
        native(source)
        if enabled:
            check_codegen(source)
            # Experiment only. The native backend deliberately keeps Wasm scalar.
            # Select the same generated narrow add when compiling with -msimd128.
            guard = '#if defined(__clang__) && !defined(__wasm__)'
            if code.count(guard) != 1:
                raise ValueError('Expected exactly one guarded vector addition')
            source = out / 'clang-vector.c'
            source.write_text(code.replace(guard, '#if defined(__wasm_simd128__)'))
        clang = out / f'clang-{mode}.wasm'
        flags = ['-msimd128'] if enabled else []
        run('clang', '--target=wasm32', '-O2', '-nostdlib', '-Wl,--no-entry',
            *flags, source, '-o', clang)
        direct = out / f'direct-{mode}' / 'module.wasm'
        build(checker, direct.parent, experimental_simd=enabled)
        for path in (clang, direct):
            report = inventory(path, enabled, prices, by_index=path == direct)
            if enabled and '0x8e i16x8.add' not in report['opcodes']:
                raise ValueError(f'No i16x8.add in {path}')
            reports[str(path.relative_to(out))] = report
            modules.append(path)

    run('node', '-e', """
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const cases = JSON.parse(process.argv[1]);
        for (const path of process.argv.slice(2)) {
            const module = new WebAssembly.Module(fs.readFileSync(path));
            const guest = new WebAssembly.Instance(module).exports;
            for (const [seed, rounds, expected] of cases)
                assert.equal(guest.narrow(seed, rounds), expected, path + ': ' + [seed, rounds]);
        }
    """, json.dumps(list(cases())), *modules)
    missing, _ = coverage(reports, prices)
    summary = {'cases_per_build': len(list(cases())), 'missing_candidates': missing,
               'compiler': run('clang', '--version').splitlines()[0]}
    (out / 'report.json').write_text(json.dumps({**summary, 'wasm': reports}, indent=2) + '\n')
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()

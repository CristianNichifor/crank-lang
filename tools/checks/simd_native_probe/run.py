#!/usr/bin/env python3
"""Opt-in native code-generation probe for integer wrapping vector addition."""
import argparse
import json
from pathlib import Path
import platform
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.integer_types import INTEGER_TYPES, FIXED_WIDTH_INTEGERS
from crank_lang.ir.ir import lower


LANES = {name: row.bits for name, row in INTEGER_TYPES.items() if name in FIXED_WIDTH_INTEGERS}


class ProbeBackend(CBackend):
    """Change only wrapping addition of integer vectors in this process."""

    def simd(self, node):
        element = node.attrs['simd_shape'].elem
        if node.value != 'wrapping_add' or element.name not in LANES:
            return super().simd(node)
        a, b = self.eager(node.children)
        ty = self.ty(node)
        result = self.temporary(ty, f'({self.ctype(ty)}){{0}}', track=False)
        unsigned = self.ctype(Ty(f'u{LANES[element.name]}'))
        vector = self.fresh('probe_type')
        x, y = self.fresh('probe_x'), self.fresh('probe_y')
        self.line(f'typedef {unsigned} {vector} __attribute__((vector_size(16)));')
        self.line(f'{vector} {x}, {y};')
        self.line(f'__builtin_memcpy(&{x}, &{a}.f_lanes, sizeof {x});')
        self.line(f'__builtin_memcpy(&{y}, &{b}.f_lanes, sizeof {y});')
        self.line(f'{x} += {y};')
        self.line(f'__builtin_memcpy(&{result}.f_lanes, &{x}, sizeof {x});')
        return result


def emit(backend_class):
    _, checker, diagnostics, _ = compile_path(HERE / 'integer.crk')
    if diagnostics:
        raise RuntimeError(diagnostics)
    backend = backend_class(lower(checker), profile='freestanding')
    source, _ = backend.generate()
    # Keep separate aggregate-ABI wrappers as disassembly boundaries. The
    # actual Crank export wrappers still use scalar slices for runtime tests.
    for element in LANES:
        name = f'lane_add_{element}'
        fn = backend.ir.functions[name]
        ty = backend.ctype(fn.attrs['return'])
        symbol = backend.function_symbols[name]
        source += (f'\n__attribute__((used, noinline)) {ty} probe_{element}({ty} a, {ty} b) '
                   f'{{ return {symbol}(a, b); }}\n')
    return source


def execute(command):
    return subprocess.run(command, cwd=ROOT, check=True, capture_output=True,
                          text=True, timeout=60).stdout


def measure(text, arch):
    """Count static instructions and identify each shape's hardware add."""
    result = {}
    for element, bits in LANES.items():
        function = re.search(rf'(?m)^\s*[0-9a-f]+ <_?probe_{element}>:\n((?:\s*[0-9a-f]+:.*\n)+)', text)
        if function is None:
            raise RuntimeError(f'Missing probe_{element} in disassembly')
        instructions = [line.strip().split(':', 1)[1].strip() for line in function[1].splitlines()]
        instructions = [line for line in instructions if 'nop' not in line]
        if arch in ('x86_64', 'amd64'):
            suffix = {8: 'b', 16: 'w', 32: 'd', 64: 'q'}[bits]
            pattern = rf'\bpadd{suffix}\b'
        elif arch in ('aarch64', 'arm64'):
            shape = {8: '16b', 16: '8h', 32: '4s', 64: '2d'}[bits]
            pattern = rf'\badd\s+v\d+\.{shape}\b'
        else:
            raise RuntimeError(f'No instruction matcher for {arch}')
        result[element] = {'instructions': len(instructions),
                           'full_width_adds': [line for line in instructions if re.search(pattern, line)]}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--clang', default='clang')
    parser.add_argument('--objdump', default='llvm-objdump')
    parser.add_argument('--target', help='Optional native cross target (compile/disassemble only)')
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs' / 'simd-native-probe')
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    arch = args.target.split('-')[0] if args.target else platform.machine().lower()
    if arch not in ('x86_64', 'amd64', 'aarch64', 'arm64'):
        parser.error('the probe supports x86-64 and arm64 native targets')
    flags = ['-std=c11', '-O2', '-ffp-contract=off', '-fno-fast-math', '-Werror',
             '-Wno-unused-variable', '-Wno-unused-function']
    target = ['--target=' + args.target, '-ffreestanding'] if args.target else []
    report = {'compiler': execute([args.clang, '--version']).splitlines()[0],
              'target': args.target or arch, 'variants': {}}
    for name, backend in [('scalar', CBackend), ('vector', ProbeBackend)]:
        source = output / f'{name}.c'
        source.write_text(emit(backend), encoding='utf-8')
        obj = output / f'{name}.o'
        execute([args.clang, *target, *flags, '-c', str(source), '-o', str(obj)])
        disassembly = execute([args.objdump, '-d', '--no-show-raw-insn', str(obj)])
        (output / f'{name}.asm').write_text(disassembly, encoding='utf-8')
        variant = {'codegen': measure(disassembly, arch), 'runtime': 'cross target; not run'}
        if name == 'vector' and any(not item['full_width_adds'] for item in variant['codegen'].values()):
            raise RuntimeError('Expected hardware vector add missing from explicit vector variant')
        if not args.target:
            executable = output / f'{name}-ubsan'
            execute([args.clang, *flags, '-fsanitize=undefined', '-fno-sanitize-recover=all',
                     str(source), str(HERE / 'harness.c'), '-o', str(executable)])
            variant['runtime'] = execute([str(executable)]).strip()
        report['variants'][name] = variant
    rendered = json.dumps(report, indent=2)
    (output / 'report.json').write_text(rendered + '\n', encoding='utf-8')
    print(rendered)


if __name__ == '__main__':
    main()

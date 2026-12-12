#!/usr/bin/env python3
"""Measure what one scalar extern "C" call costs against the same kernel in Crank.

    python3 tools/interop_call_overhead.py [--output DIR] [--json]

Builds one loop that calls kernel(acc, i) = (acc ^ i) & 1048575 in four ways
and counts user-space instructions (native_instruction_profile.count):

  guest        kernel written in Crank, --release
  extern       kernel in a Clang -O3 ELF object behind extern "C", --release
  extern-thin  the same build with --native-lto thin (the object stays ELF)
  extern-bitcode-thin, extern-bitcode-full
               the kernel as pinned LLVM bitcode (--foreign-bitcode) under
               --native-lto thin and full: the supported cross-language LTO
  lto-what-if  not a supported build: the emitted module.c of "extern" and
               kernel.c compiled together with clang -O3 -flto. It shows what
               admitting pinned LLVM bitcode would buy.

Each variant runs with two loop counts; the slope between them is the cost of
one iteration, free of process start-up. Results go to DIR/report.json
(default outputs/interop-call-overhead).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crank_lang.tooling import native_instruction_profile  # noqa: E402

COUNTS = (1_000_000, 3_000_000)
KERNEL_C = '#include <stdint.h>\nint32_t interop_kernel(int32_t a, int32_t b) { return (a ^ b) & 1048575; }\n'
GUEST_KERNEL = 'fn kernel(a: i32, b: i32) -> i32 {\n    return (a ^ b) & 1048575\n}\n'
EXTERN_KERNEL = ('extern "C" fn interop_kernel(a: i32, b: i32) -> i32;\n\n'
                 'fn kernel(a: i32, b: i32) -> i32 {\n    unsafe {\n        return interop_kernel(a, b)\n    }\n}\n')
LOOP = '''
fn run(count: i32) -> i32 {
    mut acc: i32 = 1
    mut i: i32 = 0
    while i < count {
        acc = kernel(acc, i)
        i += 1
    }
    return acc
}

fn main() -> i32 {
    print(run(COUNT))
    return 0
}
'''


def run(command):
    done = subprocess.run([str(part) for part in command], cwd=ROOT, capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"{' '.join(str(part) for part in command)}\n{done.stdout}{done.stderr}")


def build(source, output, extra=()):
    run([sys.executable, 'crank', 'build', source, '--target', 'native', '--release',
         '--native-artifact', 'exe', '-o', output, *extra])
    return output / 'program'


def programs(work, count):
    """Build every variant for one loop count; return {variant: executable}."""
    loop = LOOP.replace('COUNT', str(count))
    guest, extern = work / f'guest-{count}.crk', work / f'extern-{count}.crk'
    guest.write_text(GUEST_KERNEL + loop)
    extern.write_text(EXTERN_KERNEL + loop)
    foreign = ('--foreign-object', work / 'kernel.o')
    built = {
        'guest': build(guest, work / f'guest-{count}'),
        'extern': build(extern, work / f'extern-{count}', foreign),
        'extern-thin': build(extern, work / f'extern-thin-{count}', (*foreign, '--native-lto', 'thin')),
        **{f'extern-bitcode-{mode}': build(extern, work / f'extern-bitcode-{mode}-{count}',
                                           ('--foreign-bitcode', work / f'kernel-{mode}.bc', '--native-lto', mode))
           for mode in ('thin', 'full')},
    }
    what_if = work / f'lto-what-if-{count}'
    run(['clang', '-std=c11', '-O3', '-flto', '-fuse-ld=lld', '-I', ROOT / 'runtime/c',
         work / f'extern-{count}' / 'module.c', work / 'kernel.c', '-lm', '-o', what_if])
    built['lto-what-if'] = what_if
    return built


def measure(work):
    work.mkdir(parents=True, exist_ok=True)
    (work / 'kernel.c').write_text(KERNEL_C)
    run(['clang', '-std=c11', '-O3', '-fPIC', '-c', work / 'kernel.c', '-o', work / 'kernel.o'])
    for mode in ('thin', 'full'):
        run(['clang', '-std=c11', '-O3', '-fPIC', f'-flto={mode}', '-c', work / 'kernel.c',
             '-o', work / f'kernel-{mode}.bc'])
    totals = {}
    for count in COUNTS:
        for variant, program in programs(work, count).items():
            result = native_instruction_profile.count(program)
            if result['status']:
                raise SystemExit(f'{program} exited with {result["status"]}')
            totals.setdefault(variant, {})[count] = {
                'instructions': result['instructions'], 'branches': result['branches'],
                'stdout': result['stdout'].decode() if isinstance(result['stdout'], bytes) else result['stdout']}
    low, high = COUNTS
    rows = {}
    for variant, by_count in totals.items():
        if by_count[low]['stdout'] != totals['guest'][low]['stdout']:
            raise SystemExit(f'{variant} printed a different result than guest')
        rows[variant] = {
            'instructions': {str(count): by_count[count]['instructions'] for count in COUNTS},
            'instructions_per_iteration': (by_count[high]['instructions'] - by_count[low]['instructions']) / (high - low),
            'branches_per_iteration': (by_count[high]['branches'] - by_count[low]['branches']) / (high - low),
        }
    return {'format': 'crank.interop-call-overhead.v1', 'counts': list(COUNTS), 'variants': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs' / 'interop-call-overhead')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    ok, reason = native_instruction_profile.available()
    if not ok:
        raise SystemExit(f'instruction counters unavailable: {reason}')
    report = measure(args.output.resolve())
    (args.output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    if args.json:
        print(json.dumps(report, indent=2))
        return
    print(f"{'variant':<20} {'instr/iter':>10} {'branch/iter':>11}")
    for variant, row in report['variants'].items():
        print(f"{variant:<20} {row['instructions_per_iteration']:>10.2f} {row['branches_per_iteration']:>11.2f}")
    print(f"report: {args.output / 'report.json'}")


if __name__ == '__main__':
    main()

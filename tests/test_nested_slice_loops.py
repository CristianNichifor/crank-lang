"""Preserve an outer slice element across a nested iteration and owner replacement."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from tools.checks import batches, stale_views


# Reduced from seed 19000093. Keep the allocation order and both early exits:
# the second outer byte was zero in a native release build, ending the loop.
NESTED = batches.Case('''fn NAME() -> Error!void {
    mut m = try mk(1)
    mut r = try mr(21)
    mut l = try ml(51)
    mut en = try me()
    let i0: usize = 0
    let i1: usize = 1
    for outer in names(K { m: ref l[i1] }) {
        let bytes = idg(u8, namesof(l[i0]))
        for inner in datb(B { s: bytes, arr: [4]u8 { 1, 2, 3, 4 }, n: 0 }) {
            m.id += 1
            print(inner)
            if inner == 0 { break }
        }
        m = try mk(9)
        print(outer)
        if outer == 0 { break }
    }
}
''', '51\n51\n51\n61\n' * 3)


def release_details(source):
    """Compare the same C in CI only, without touching the actual release executable."""
    text = source.read_text()
    details = []
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        from crank_lang.backends.c.native_build import host_target
        target = host_target()
        if os.environ.get("REPLAY_NESTED"):
            shutil.copyfile(source, "probe.c")
            subprocess.run(["clang", "-O3", "-std=c11", "-ffp-contract=off", "-S", "-emit-llvm", str(source), "-o", "probe.ll"], check=True)
        exe = source.parent / ('probe-' + target.program_name)
        for options in (['-O3'], ['-O2'], ['-O3', '-fno-unroll-loops'], ['-O3', '-fno-inline'],
                        ['-O3', '-fno-strict-aliasing'], ['-O0']):
            command = ['clang', '-std=c11', *options, '-gline-tables-only', '-ffp-contract=off', '-fno-fast-math',
                       '-w', str(source), *target.link_options(), *target.math_library(), '-o', str(exe)]
            try:
                build = subprocess.run(command, capture_output=True, timeout=30)
                if build.returncode:
                    result = f'compile {build.returncode} {build.stderr[:400]!r}'
                else:
                    run = subprocess.run([exe], capture_output=True, timeout=5)
                    result = f'exit {run.returncode} stdout {run.stdout[:240]!r} stderr {run.stderr[:240]!r}'
            except (OSError, subprocess.SubprocessError) as error:
                result = str(error)
            details.append(f'{" ".join(options)} {result}')
    for name in ('go0', 'ml', 'names', 'mk', 'namesof', 'datb'):
        body = re.search(rf'u_function_{name}_\w+\([^;\n]*\)\n\{{.*?\n\}}', text, re.S)
        details.append(body[0] if body else f'No C body found for {name}')
    return '\n'.join(details)


class NestedSliceLoops(unittest.TestCase):
    def check_output(self, backend):
        with tempfile.TemporaryDirectory() as work:
            verdict = batches.fault(stale_views.PRELUDE, NESTED, work, (backend,))
            if verdict != ('safe, accepted', None):
                # The temporary build is discarded at the end of the test.
                source = Path(work) / 'release/module.c'
                if backend == 'release' and source.is_file():
                    self.fail(f'{verdict}\n{release_details(source)}')
                self.fail(str(verdict))

    def test_interpreter(self):
        self.check_output('interpreter')

    @unittest.skipUnless(shutil.which('clang'), 'native release requires Clang')
    def test_native_release(self):
        self.check_output('release')

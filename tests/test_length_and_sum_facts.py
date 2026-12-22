"""Length facts and bounded sums: the same traps on every backend, and loops that Clang can vectorise."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/length-and-sum-facts.crk'


class LengthAndSumFacts(unittest.TestCase):
    def test_every_backend_traps_alike(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            if backend == 'native' and not shutil.which('clang'): continue
            if backend.endswith('wasm') and not (shutil.which('clang') and shutil.which('node')): continue
            with self.subTest(backend=backend):
                done = subprocess.run([sys.executable, ROOT / 'crank', 'test', '--backend', backend, FIXTURE],
                                      cwd=ROOT, capture_output=True, text=True, timeout=300)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn('27/27', done.stdout)

    def emitted(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE)
        self.assertEqual(diagnostics, [])
        source, _ = CBackend(checker).generate()
        return source, dict(re.findall(r'u_function_(\w+?)_[0-9a-f]{12}\([^;{]*\)\n\{(.*?)\n\}\n', source, re.S))

    def test_only_a_proven_length_drops_the_check(self):
        _, bodies = self.emitted()
        checks = {name: bodies[name].count('uni_index(') for name in
                  ('axpy', 'scaled', 'returned', 'four', 'through', 'longer', 'either', 'unequal', 'four_more', 'rebound')}
        self.assertEqual(checks, {'axpy': 0, 'scaled': 0, 'returned': 0, 'four': 0, 'through': 1, 'longer': 1, 'either': 1,
                                  'unequal': 1, 'four_more': 1, 'rebound': 1})

    def test_windows_slice_snapshot_beside_a_split_buffer(self):
        _, _, checker, diagnostics = compile_source("""fn copy(out: mut []i32, src: ref Buffer(i32)) {
    assert(out.len == src.len)
    for i in 0..out.len { out[i] = src[i] }
}
fn main() {}
""")
        self.assertEqual(diagnostics, [])
        with patch.object(sys, 'platform', 'win32'):
            source, _ = CBackend(checker, whole=True).generate()
        self.assertEqual(source.count('= incoming_out;'), 1)
        self.assertEqual(source.count('{.data=data_src, .len=len_src};'), 1)
        self.assertNotIn('incoming_src', source)

    def scaled_kernel(self):
        # Compile just the fixture's kernel without a Windows SDK or CRT.
        kernel = re.search(r'fn scaled\(.*?\n\}', FIXTURE.read_text(), re.S)[0]
        _, _, checker, diagnostics = compile_source('export extern "C" ' + kernel)
        self.assertEqual(diagnostics, [])
        return checker

    @unittest.skipUnless(shutil.which('clang'), 'Clang is required')
    def test_wasm_does_not_use_windows_argument_snapshots(self):
        with tempfile.TemporaryDirectory() as folder:
            build(self.scaled_kernel(), Path(folder), target='wasm', profile='freestanding')
            source = (Path(folder) / 'module.c').read_text()
            self.assertIn('arg_out', source)
            self.assertNotIn('incoming_out', source)

    @unittest.skipUnless(shutil.which('clang'), 'Clang is required')
    def test_windows_indirect_slice_arguments_keep_the_loop_bound(self):
        checker = self.scaled_kernel()
        with patch.object(sys, 'platform', 'win32'):
            source, _ = CBackend(checker, profile='freestanding').generate()
        done = subprocess.run(['clang', '--target=x86_64-pc-windows-msvc', '-O3', '-S', '-emit-llvm',
                               '-x', 'c', '-', '-o', '-', '-Rpass=loop-vectorize'],
                              input=keep_loops(source), capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('remark: vectorized loop', done.stderr)
        self.assertRegex(done.stdout, r'load <\d+ x double>')

    @unittest.skipUnless(shutil.which('clang'), 'Clang is required')
    def test_clang_vectorises_the_loops(self):
        source, _ = self.emitted()
        with tempfile.TemporaryDirectory() as folder:
            unit = Path(folder) / 'module.c'
            unit.write_text(keep_loops(source))
            done = subprocess.run(['clang', '-O3', '-c', unit, '-o', Path(folder) / 'module.o', '-Rpass=loop-vectorize',
                                   '-fdiagnostics-format=clang', '-fno-color-diagnostics'],
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            lines = {int(line) for line in re.findall(r'module\.c:(\d+):\d+: remark: vectorized loop', done.stderr)}
        starts = [(number, name) for number, line in enumerate(unit_lines(source), 1)
                  for name in re.findall(r'u_function_(\w+?)_[0-9a-f]{12}\([^;]*\)$', line)]
        vectorised = {max(start for start in starts if start[0] <= line)[1] for line in lines if line >= starts[0][0]}
        self.assertLessEqual({'scaled', 'sum_i32', 'sum_u32', 'wide', 'wide_u32', 'bytes'}, vectorised)


def keep_loops(source):
    return re.sub(r'static inline __attribute__\(\(unused\)\) (?=\S+ u_function_)', '__attribute__((noinline, used)) ', source)


def unit_lines(source): return source.split('\n')


if __name__ == '__main__':
    unittest.main()

"""Names, records and symbols of module.h as C and C++ hosts meet them, with one library and with two."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER_CHECKS = (('clang', '-std=c11'), ('gcc', '-std=gnu17'), ('clang++', '-std=c++17'), ('g++', '-std=c++17'))


@unittest.skipUnless(shutil.which('clang'), 'clang not installed')
class HostGapTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def run_tool(self, *command):
        return subprocess.run(list(map(str, command)), cwd=self.folder, capture_output=True, text=True, timeout=120)

    def build(self, name, source, *options):
        (self.folder / f'{name}.crk').write_text(source)
        return self.run_tool(sys.executable, ROOT / 'crank.py', 'build', f'{name}.crk', '--target', 'native', '--release', *options, '-o', name)

    def built(self, name, source, *options):
        done = self.build(name, source, *options)
        self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[:1500])
        return (self.folder / name / 'module.h').read_text()

    def refused(self, name, source):
        done = self.build(name, source)
        self.assertIn('error[E325]', done.stdout + done.stderr)
        return done.stdout + done.stderr

    def host(self, text, *inputs):
        (self.folder / 'host.c').write_text(text)
        done = self.run_tool('clang', '-std=gnu11', '-w', 'host.c', *inputs, '-lm', '-pthread', '-o', 'host')
        self.assertEqual(done.returncode, 0, done.stderr[:1500])
        done = self.run_tool('./host')
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def check_header(self, name, before=''):
        for compiler, standard in HEADER_CHECKS:
            if not shutil.which(compiler): continue
            file = self.folder / ('check.cpp' if '++' in compiler else 'check.c')
            file.write_text(f'#include <stdlib.h>\n#include "{name}/module.h"\n{before}')
            done = self.run_tool(compiler, standard, '-fsyntax-only', file)
            self.assertEqual(done.returncode, 0, f'{compiler}: {done.stderr[:600]}')

    def test_pointer_fields_keep_their_type(self):
        header = self.built('library', 'extern "C" type R { q: MutPtr(i32), r: Ptr(u8), n: i32 }\n'
                                       'export extern "C" fn rd(r: R) -> i32 { return r.n }\n')
        self.assertIn('struct R { int32_t *q; const uint8_t *r; int32_t n; };', header)
        self.check_header('library', 'int32_t go(int32_t *v) { const uint8_t b = 1; struct R r = {v, &b, 1}; return rd(r); }\n')

    def test_a_record_may_hold_one_declared_after_it(self):
        self.built('library', 'extern "C" type Outer { i: Inner }\nextern "C" type Inner { v: i8 }\n'
                              'export extern "C" fn go(o: Outer) -> i8 { return o.i.v }\n')
        self.check_header('library')

    def test_a_bool_field_can_be_written(self):
        self.built('library', 'extern "C" type R { z: i8, a: bool, b: [2]bool }\n'
                              'export extern "C" fn set(v: mut []R) { for mut q in v { q.a = true q.b[1] = true } }\n')
        host = ('#include <stdio.h>\n#include "library/module.h"\n'
                'int main(void) { struct R r = {0}; set(&r, 1); printf("%d%d%d\\n", r.a, r.b[0], r.b[1]); return 0; }\n')
        self.assertEqual(self.host(host, self.folder / 'library/module.so'), '101\n')


if __name__ == '__main__': unittest.main()

"""Open gaps of export extern "C" fn and its C records; each case fails until its gap is closed."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BUMP = 'export extern "C" fn bump(v: mut []i64) { for mut x in v { x += 1 } }\n'


@unittest.skipUnless(shutil.which('clang'), 'Clang is required')
class CExportGaps(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def run_tool(self, *command):
        return subprocess.run([str(part) for part in command], cwd=self.folder, capture_output=True, text=True, timeout=120)

    def build(self, name, source, *options):
        (self.folder / f'{name}.crk').write_text(source)
        return self.run_tool(sys.executable, ROOT / 'crank', 'build', f'{name}.crk', '--target', 'native', '-o', name, *options)

    def built(self, name, source, *options):
        done = self.build(name, source, *options)
        self.assertEqual(done.returncode, 0, (done.stdout + done.stderr)[-1500:])

    def test_int64_elements_may_alias_the_callers(self):
        self.built('out', BUMP, '--release')
        (self.folder / 'host.c').write_text('''#include "out/module.c"
#include "out/module.h"
__attribute__((noinline)) int64_t go(int64_t *v) { *v = 1; bump(v, 1); return *v; }
int main(int argc, char **argv) { int64_t x[1] = {argc}; return (int)go(x); }
''')
        done = self.run_tool('clang', '-std=c11', '-O2', '-w', 'host.c', '-o', 'host', '-lm', '-lpthread')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.run_tool('./host').returncode, 2)

    def test_a_field_of_i64_can_be_written(self):
        self.built('out', 'extern "C" type P { a: i64 }\nexport extern "C" fn next(p: P) -> P { mut q = p q.a = 5 return q }\n')

    def test_a_record_may_have_an_array_field(self):
        self.built('out', 'extern "C" type P { a: [3]u16 }\nexport extern "C" fn last(p: P) -> u16 { return p.a[2] }\n')

    def test_a_foreign_header_with_another_field_type_is_refused(self):
        (self.folder / 'old.h').write_text('#include <stdint.h>\nstruct P { float a; };\nint32_t get(struct P);\n')
        done = self.build('out', 'extern "C" type P { a: i32 }\nexport extern "C" fn get(p: P) -> i32 { return p.a }\n',
                          '--foreign-header', 'old.h')
        self.assertIn('E213', done.stdout + done.stderr)

    def test_two_module_headers_fit_in_one_file(self):
        self.built('one', 'export extern "C" fn first(a: i32) -> i32 { return a }\n')
        self.built('two', 'export extern "C" fn second(a: i32) -> i32 { return a }\n')
        (self.folder / 'host.c').write_text('#include "one/module.h"\n#include "two/module.h"\nint32_t go(void) { return first(1) + second(2); }\n')
        done = self.run_tool('clang', '-std=c11', '-fsyntax-only', 'host.c')
        self.assertEqual(done.returncode, 0, done.stderr)

    @unittest.skipUnless(shutil.which('g++'), 'G++ is required')
    def test_the_header_of_a_program_with_imports_is_cxx(self):
        (self.folder / 'c.c').write_text('int twice(int a) { return 2 * a; }\n')
        self.assertEqual(self.run_tool('clang', '-fPIC', '-c', 'c.c', '-o', 'c.o').returncode, 0)
        self.built('out', 'extern "C" type P { a: i32 }\nextern "C" fn twice(a: i32) -> i32;\n'
                   'export extern "C" fn get(p: P) -> i32 { unsafe { return twice(p.a) } }\n', '--foreign-object', 'c.o')
        (self.folder / 'host.cpp').write_text('#include "out/module.h"\nint go(P p) { return get(p); }\n')
        done = self.run_tool('g++', '-fsyntax-only', 'host.cpp')
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == '__main__':
    unittest.main()

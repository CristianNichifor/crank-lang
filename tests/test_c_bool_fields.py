"""Bool fields of C records: written and lent in place, and read as "not 0" whatever byte C left there."""
from pathlib import Path
import shutil
import unittest

from tests.test_c_exports import CLANG, ROOT, CExportTestCase, PIC, PROGRAM_EXE, HOST_EXE, HOST_LIBS, WINDOWS

FIXTURE = (ROOT / 'tests/pass/c-bool-fields.crk').read_text()
LIBRARY = FIXTURE[:FIXTURE.index('fn main()')]
EVERY_READ = 28671  # what ways() of the fixture gives when every read is true
COMPILERS = [name for name in ('clang', 'gcc') if shutil.which(name)]

HOST = '''#include <stdio.h>
#include <string.h>
#include "module.h"
int main(void) {
    struct R r[2];
    memset(r, 2, sizeof r);
    printf("%d\\n", ways(r, 1));
    unsigned char before[sizeof r]; memcpy(before, r, sizeof r);
    memset(r, 0, sizeof r);
    printf("%d\\n", ways(r, 1));
    set_all(r, 2);
    for (int i = 0; i < 2; i++) printf("%d %d %d %d %d %d\\n", r[i].a, r[i].b[0], r[i].b[1], r[i].c.k, r[i].d[0].k, r[i].d[1].k);
    memcpy(r, before, sizeof r);
    set_all(r, 2);
    struct R q = changed((struct R){.z = 1, .a = true});
    printf("%d %d %d %d %d\\n", q.a, q.b[0], q.b[1], q.c.k, q.c.n);
    unsigned char *bytes = (unsigned char *)&r[0].b;
    printf("%d %d\\n", bytes[0], bytes[1]);
    return 0;
}
'''
HOST_OUTPUT = [str(EVERY_READ), '0', '1 0 0 1 0 1', '1 0 0 1 0 1', '0 1 1 1 7', '1 0']

NODE = '''import {readFile} from 'node:fs/promises';
import {instantiate} from '%(root)s/runtime/js/wasm-runtime.mjs';
const {exports: e} = await instantiate(await readFile(process.argv[2]));
const at = e.crank_alloc(64);
const fill = (byte) => new Uint8Array(e.memory.buffer, at, 64).fill(byte);
fill(2); const all = e.ways(at, 1);
fill(0); console.log(all, e.ways(at, 1));
'''

POINTERS = '''import "base:c"

extern "C" fn flags() -> Ptr(bool);

fn held(xs: []bool) -> i32 {
    mut n: i32 = 0
    for x in xs { if x == true { n += 1 } }
    return n
}

fn main() {
    unsafe {
        let p = flags()
        let first = c.read(p)
        print(first == true, held(c.slice_from(p, 3)))
    }
}
'''


@unittest.skipUnless(CLANG, 'needs clang')
class CBoolFieldTests(CExportTestCase):
    def test_a_c_host_with_other_bytes(self):
        for options in ((), ('--release',)):
            self.build(LIBRARY, *options)
            self.source(HOST, 'host.c')
            for compiler in COMPILERS:
                with self.subTest(options=options, compiler=compiler):
                    built = self.run_tool(compiler, '-std=c11', '-O2', '-w', f'-I{self.out}', 'host.c', self.out / 'module.c', *HOST_LIBS, '-o', HOST_EXE)
                    self.assertEqual(built.returncode, 0, built.stderr)
                    done = self.run_tool(self.root / HOST_EXE)
                    self.assertEqual((done.returncode, done.stdout.splitlines()), (0, HOST_OUTPUT), done.stderr)

    def test_the_emitted_c_has_no_undefined_bool_load(self):
        self.build(LIBRARY)
        self.source(HOST, 'host.c')
        built = self.run_tool('clang', '-std=c11', '-g', '-w', '-fsanitize=undefined', '-fsanitize-trap=all' if WINDOWS else '-fno-sanitize-recover=all', f'-I{self.out}', 'host.c',
                              self.out / 'module.c', *HOST_LIBS, '-o', HOST_EXE)
        self.assertEqual(built.returncode, 0, built.stderr)
        done = self.run_tool(self.root / HOST_EXE)
        self.assertEqual((done.returncode, done.stdout.splitlines()), (0, HOST_OUTPUT), done.stderr)

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_a_wasm_host_with_other_bytes(self):
        host = self.source(NODE % {'root': ROOT.as_uri()}, 'host.mjs')
        for backend in ('direct', 'clang'):
            with self.subTest(backend=backend):
                self.crank('build', self.source(LIBRARY), '--target', 'wasm', '--wasm-backend', backend, '-o', self.out)
                done = self.run_tool('node', host, self.out / 'module.wasm')
                self.assertEqual((done.returncode, done.stdout), (0, f'{EVERY_READ} 0\n'), done.stderr)

    def test_bools_behind_a_c_pointer(self):
        self.source('#include <stdbool.h>\nstatic unsigned char b[3] = {2, 0, 255};\nconst bool *flags(void) { return (const bool *)b; }\n', 'flags.c')
        self.assertEqual(self.run_tool('clang', '-O2', *PIC, '-c', 'flags.c', '-o', 'flags.o').returncode, 0)
        for options in ((), ('--release',)):
            with self.subTest(options=options):
                self.build(POINTERS, '--foreign-object', 'flags.o', *options)
                self.assertEqual(self.run_tool(self.out / PROGRAM_EXE).stdout, 'true 2\n')

    def test_other_programs_keep_plain_bool_code(self):
        source = 'fn f(x: mut bool, y: bool) -> bool { x = x == y return x }\nfn main() { mut a = true print(f(mut a, false)) }\n'
        record = 'extern "C" type P { n: i32, %s }\nexport extern "C" fn n(p: P) -> i32 { return p.n }\n'
        text = {}
        for name in ('m: i32', 'm: bool'):
            self.build(source + record % name)
            text[name] = (self.out / 'module.c').read_text().count(') != 0;')
        self.assertLess(text['m: i32'], text['m: bool'])


if __name__ == '__main__':
    unittest.main()

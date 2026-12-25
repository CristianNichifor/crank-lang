"""Names, records and symbols of module.h as C and C++ hosts meet them, with one library and with two."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_c_exports import PIC, PROGRAM_EXE, HOST_EXE, HOST_LIBS, WINDOWS, windows_import_library

ROOT = Path(__file__).resolve().parents[1]
HEADER_CHECKS = (('clang', '-std=c11'), ('gcc', '-std=gnu17'), ('clang++', '-std=c++17'), ('g++', '-std=c++17'))

# Each program must be refused with E325 or E213, or have a module.h that C and C++ compile.
NAMES = {
    'an enum that is a keyword': 'error union { A }\nexport extern "C" fn go() -> union!i32 { fail union.A }\n',
    'an enum that is a C++ keyword': 'error class { A }\nexport extern "C" fn go() -> class!i32 { fail class.A }\n',
    'two codes of one name': 'error A { B_C }\nerror A_B { C }\nexport extern "C" fn go() -> A!i32 { fail A.B_C }\n'
                             'export extern "C" fn other() -> A_B!i32 { fail A_B.C }\n',
    'a code and an export': 'error E { A }\nexport extern "C" fn E_A() -> E!i32 { fail E.A }\n',
    'a code that is a macro': 'error EXIT { SUCCESS, FAILURE }\nexport extern "C" fn go() -> EXIT!i32 { fail EXIT.FAILURE }\n',
    'a field that is a C++ keyword': 'extern "C" type R { class: i32 }\nexport extern "C" fn go(r: R) -> i32 { return r.class }\n',
    'a field that is a type': 'extern "C" type R { int32_t: i32, b: i32 }\nexport extern "C" fn go(r: R) -> i32 { return r.b }\n',
    'a field that is a macro': 'extern "C" type R { linux: i32 }\nexport extern "C" fn go(r: R) -> i32 { return r.linux }\n',
    'a record that is a C++ keyword': 'extern "C" type class { a: i32 }\nexport extern "C" fn go(r: class) -> i32 { return r.a }\n',
    'a parameter that is a macro': 'export extern "C" fn go(INT32_MAX: i32) -> i32 { return INT32_MAX }\n',
    'an export that is a macro': 'export extern "C" fn INT32_MAX() -> i32 { return 1 }\n',
    'a field that is a macro of stdio.h': 'extern "C" type R { EOF: i32 }\nexport extern "C" fn go(r: R) -> i32 { return r.EOF }\n',
    'a field named like generated code': 'extern "C" type R { a: i32, f_a: i32 }\nexport extern "C" fn go(r: R) -> i32 { return r.a + r.f_a }\n',
    'a record of time.h': 'extern "C" type timespec { a: i32 }\nexport extern "C" fn go(r: timespec) -> i32 { return r.a }\n',
    'a record of sys/stat.h': 'extern "C" type stat { a: i32 }\nexport extern "C" fn go(r: stat) -> i32 { return r.a }\n',
    'an export of C23': 'export extern "C" fn unreachable() -> i32 { return 1 }\n',
    'a parameter that is reserved': 'export extern "C" fn go(__x: i32, __linux__: i32, _Bool: i32) -> i32 { return __x }\n',
    'an export that is a type': 'export extern "C" fn uintptr_t() -> i32 { return 1 }\n',
}

SHARED = '''error Bad { Low = "low in NAME" }
export extern "C" fn NAME(n: i32) -> Bad!i32 { if n < 0 { fail Bad.Low } return n }
'''
SHARED_HOST = '''#include <stdio.h>
#include "one/module.h"
#include "two/module.h"
int main(void) {
    int32_t n;
    printf("%s %s\\n", one_Bad_message(one(-1, &n)), two_Bad_message(two(-1, &n)));
    return 0;
}
'''

ARENA = '''import "base:mem"

pub error Error { include mem.ArenaError, include mem.Error }

error E { Arena }
fn fill(space: mut Arena, n: i32) -> Error!i64 {
    mut b = try buffer.reserve(i32, mut space, 64)
    for i in 0 as i32..64 { try buffer.push(mut b, n + i) }
    mut s: i64 = 0
    for x in b { s += x as i64 }
    return s
}
fn inner(n: i32) -> Error!i64 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 1024)
    return try fill(mut space, n)
}
export extern "C" fn job(n: i32) -> E!i64 { return inner(n) catch |_e| { fail E.Arena } }
'''
ARENA_HOST = '''#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
#endif
#include <stdio.h>
#include "library/module.h"
#ifdef _WIN32
static DWORD WINAPI run(void *argument)
#else
static void *run(void *argument)
#endif
{
    long bad = 0;
    for (int32_t n = 0; n < 20000; n++) {
        int64_t sum = -1;
        if (job(n, &sum) || sum != 64LL * n + 2016) bad++;
    }
#ifdef _WIN32
    return (DWORD)bad;
#else
    return (void *)bad;
#endif
}
int main(void) {
    long bad = 0;
#ifdef _WIN32
    HANDLE threads[4];
    for (int i = 0; i < 4; i++) {
        threads[i] = CreateThread(NULL, 0, run, NULL, 0, NULL);
        if (!threads[i]) return 1;
    }
    for (int i = 0; i < 4; i++) {
        DWORD one;
        if (WaitForSingleObject(threads[i], INFINITE) != WAIT_OBJECT_0 || !GetExitCodeThread(threads[i], &one)) return 1;
        CloseHandle(threads[i]);
        bad += one;
    }
#else
    pthread_t threads[4];
    for (int i = 0; i < 4; i++) pthread_create(&threads[i], 0, run, 0);
    for (int i = 0; i < 4; i++) { void *one; pthread_join(threads[i], &one); bad += (long)one; }
#endif
    printf("%ld\\n", bad);
    return 0;
}
'''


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

    def host(self, text, *inputs, exports=()):
        if WINDOWS and inputs[0].suffix == '.so':
            if len(inputs) == 2:
                exports = (('one', 'one_Bad_message'), ('two', 'two_Bad_message'))
            inputs = [windows_import_library(path, self.folder, f'guest{i}.dll', symbols)
                      for i, (path, symbols) in enumerate(zip(inputs, exports, strict=True))]
        (self.folder / 'host.c').write_text(text)
        done = self.run_tool('clang', '-std=gnu11', '-w', 'host.c', *inputs, *HOST_LIBS, '-o', HOST_EXE)
        self.assertEqual(done.returncode, 0, done.stderr[:1500])
        done = self.run_tool(self.folder / HOST_EXE)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def check_header(self, name, before=''):
        for compiler, standard in HEADER_CHECKS:
            if not shutil.which(compiler): continue
            file = self.folder / ('check.cpp' if '++' in compiler else 'check.c')
            file.write_text(f'#include <stdlib.h>\n#include "{name}/module.h"\n{before}')
            done = self.run_tool(compiler, standard, '-fsyntax-only', file)
            self.assertEqual(done.returncode, 0, f'{compiler}: {done.stderr[:600]}')

    def test_names_in_the_header_are_checked(self):
        for number, (case, source) in enumerate(NAMES.items()):
            with self.subTest(case):
                done = self.build(f'names{number}', source)
                if done.returncode:
                    self.assertRegex(done.stdout + done.stderr, r'error\[E(325|213)\]')
                else: self.check_header(f'names{number}')

    def test_two_libraries_may_have_an_error_enum_of_one_name(self):
        crt_symbols = set()
        if WINDOWS:
            # At -O0 the UCRT emits inline stdio functions as external COFF
            # definitions. Measure them with the same compiler and headers.
            (self.folder / 'stdio_probe.c').write_text(
                '#include <stdio.h>\n'
                'int probe(char *p, size_t n, int i) { return snprintf(p, n, "%d", i); }\n')
            compiled = self.run_tool('clang', '-w', '-c', 'stdio_probe.c', '-o', 'stdio_probe.o')
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            crt = self.run_tool('llvm-nm', '-g', '--defined-only', 'stdio_probe.o')
            self.assertEqual(crt.returncode, 0, crt.stderr)
            crt_symbols = {tuple(line.split()[-2:]) for line in crt.stdout.splitlines()}
            crt_symbols.remove(('T', 'probe'))
        for name in ('one', 'two'):
            self.built(name, SHARED.replace('NAME', name))
            self.assertEqual(self.run_tool('clang', '-w', *PIC, '-c', f'{name}/module.c', '-o', f'{name}.o').returncode, 0)
            self.assertEqual(self.run_tool('llvm-ar' if WINDOWS else 'ar', 'rcs', f'{name}/lib{name}.a', f'{name}.o').returncode, 0)
            darwin = sys.platform == 'darwin'
            # BSD nm labels weak Mach-O data as D in its ordinary output.
            # Request the section and linkage so weak definitions stay distinct.
            flags = ('-U', '-m') if darwin else ('--defined-only',)
            listed = self.run_tool('llvm-nm' if WINDOWS else 'nm', '-g', *flags, f'{name}.o')
            self.assertEqual(listed.returncode, 0, listed.stderr)
            symbols = []
            for line in listed.stdout.splitlines():
                fields = line.split()
                kind, symbol = fields[-2:]
                if (kind, symbol) in crt_symbols:
                    continue
                # Clang gives COFF string literals external COMDAT names.
                # They have no C identifiers and are folded by the linker.
                if WINDOWS and kind == 'R' and symbol.startswith('??_C@'):
                    continue
                if darwin:
                    self.assertIn('external', fields)
                    self.assertTrue(symbol.startswith('_'), line)
                    kind = 'W' if 'weak' in fields else 'external'
                    symbol = symbol[1:]
                symbols.append((kind, symbol))
            self.assertEqual({symbol for kind, symbol in symbols if kind not in 'VW'}, {name, f'{name}_Bad_message', f'{name}_on_trap'})
            self.assertEqual({symbol for kind, symbol in symbols if kind in 'VW' and not symbol.startswith('uni_')}, set())
        for kind in ('module.so', 'module.c', 'lib%s.a'):
            with self.subTest(kind):
                paths = [self.folder / name / (kind % name if '%' in kind else kind) for name in ('one', 'two')]
                self.assertEqual(self.host(SHARED_HOST, *paths), 'low in one low in two\n')

    def test_the_library_is_the_name_of_the_root_file(self):
        header = self.built('my-codec.v2', SHARED.replace('NAME', 'go'))
        self.assertIn('const char *my_codec_v2_Bad_message(int32_t code);', header)
        self.check_header('my-codec.v2')
        self.assertIn('which is not a C name', self.refused('2d', SHARED.replace('NAME', 'go')))
        self.assertIn('which is reserved for the runtime', self.refused('uni_x', SHARED.replace('NAME', 'go')))

    def test_an_export_with_an_arena_runs_on_several_threads(self):
        for options in ((), ('--memory-limit', '1MiB')):
            with self.subTest(options=options):
                shutil.rmtree(self.folder / 'library', ignore_errors=True)
                self.built('library', ARENA, *options)
                self.assertEqual(self.host(ARENA_HOST, self.folder / 'library/module.so', exports=[['job']]), '0\n')

    def test_pointer_fields_keep_their_type(self):
        header = self.built('library', 'extern "C" type R { q: MutPtr(i32), r: Ptr(u8), n: i32 }\n'
                                       'export extern "C" fn rd(r: R) -> i32 { return r.n }\n')
        self.assertIn('struct R { int32_t *q; const uint8_t *r; int32_t n; };', header)
        self.check_header('library', 'int32_t go(int32_t *v) { const uint8_t b = 1; struct R r = {v, &b, 1}; return rd(r); }\n')

    def test_the_header_has_only_the_records_of_the_exports(self):
        (self.folder / 'c.c').write_text('int f(int a) { return a; }\n')
        self.assertEqual(self.run_tool('clang', *PIC, '-c', 'c.c', '-o', 'c.o').returncode, 0)
        source = ('extern "C" type Own { new: i32 }\nextern "C" type Part { v: i32 }\nextern "C" type R { p: Ptr(Part), call: CFn(fn(Last) -> i32) }\n'
                  'extern "C" type Last { v: i32 }\nextern "C" fn f(o: Own) -> i32;\n'
                  'export extern "C" fn go(r: R) -> i32 { unsafe { return f(Own { new: 1 }) } }\n')
        header = self.built('library', source, '--foreign-object', 'c.o')
        self.assertNotIn('struct Own', header)
        self.check_header('library', 'int32_t use(struct R r, struct Last l, struct Part p) { return go(r) + r.call(l) + r.p->v + p.v; }\n')
        self.assertIn('struct Own', (self.folder / 'library/module.imports.h').read_text())

    def test_a_record_may_hold_one_declared_after_it(self):
        self.built('library', 'extern "C" type Outer { i: Inner }\nextern "C" type Inner { v: i8 }\n'
                              'export extern "C" fn go(o: Outer) -> i8 { return o.i.v }\n')
        self.check_header('library')

    def test_a_record_of_an_imported_module_keeps_its_name(self):
        (self.folder / 'geo.crk').write_text('pub extern "C" type Pt { x: i32 }\nexport extern "C" fn geo_id(p: Pt) -> Pt { return p }\n')
        header = self.built('library', 'import geo.{geo_id}\nexport extern "C" fn one() -> i32 { return 1 }\n')
        self.assertIn('struct Pt geo_id(struct Pt p);', header)
        self.check_header('library')

    def test_two_records_of_one_name(self):
        for name, fields in (('geo', 'x: i32'), ('map', 'x: i32'), ('other', 'x: i64')):
            (self.folder / f'{name}.crk').write_text(f'pub extern "C" type Pt {{ {fields} }}\nexport extern "C" fn {name}_id(p: Pt) -> Pt {{ return p }}\n')
        self.built('same', 'import geo.{geo_id}\nimport map.{map_id}\nexport extern "C" fn one() -> i32 { return 1 }\n')
        self.check_header('same')
        self.assertIn('the record Pt has the C name Pt, which another record in ', self.refused(
            'different', 'import geo.{geo_id}\nimport other.{other_id}\nexport extern "C" fn one() -> i32 { return 1 }\n'))

    def test_the_imports_header_has_the_declared_names_in_order(self):
        (self.folder / 'c.c').write_text('struct Inner { signed char v; }; struct Outer { struct Inner i; }; int f(struct Outer o) { return o.i.v; }\n')
        self.assertEqual(self.run_tool('clang', *PIC, '-c', 'c.c', '-o', 'c.o').returncode, 0)
        (self.folder / 'c.h').write_text('struct Inner { signed char v; }; struct Outer { struct Inner i; }; int f(struct Outer o);\n')
        (self.folder / 'lib.crk').write_text('extern "C" type Outer { i: Inner }\nextern "C" type Inner { v: i8 }\nextern "C" fn f(o: Outer) -> i32;\n'
                                             'export extern "C" fn g(o: Outer) -> i32 { unsafe { return f(o) } }\n')
        self.built('library', 'import lib.{g}\nexport extern "C" fn one() -> i32 { return 1 }\n', '--foreign-object', 'c.o', '--foreign-header', 'c.h')
        self.assertIn('int32_t f(struct Outer);', (self.folder / 'library/module.imports.h').read_text())
        self.check_header('library', '#include "library/module.imports.h"\n')

    def test_a_bool_field_can_be_written(self):
        self.built('library', 'extern "C" type R { z: i8, a: bool, b: [2]bool }\n'
                              'export extern "C" fn set(v: mut []R) { for mut q in v { q.a = true q.b[1] = true } }\n')
        host = ('#include <stdio.h>\n#include "library/module.h"\n'
                'int main(void) { struct R r = {0}; set(&r, 1); printf("%d%d%d\\n", r.a, r.b[0], r.b[1]); return 0; }\n')
        self.assertEqual(self.host(host, self.folder / 'library/module.so', exports=[['set']]), '101\n')

    def test_the_header_of_imports_defines_a_struct_once(self):
        (self.folder / 'area.crk').write_text('extern "C" type Pt { z: f64 }\nextern "C" fn size(p: Pt) -> f64;\n'
                                              'pub fn area() -> f64 { unsafe { return size(Pt { z: 1.0 }) } }\n')
        (self.folder / 'size.c').write_text('struct Pt { double z; };\ndouble size(struct Pt p) { return p.z; }\n')
        self.assertEqual(self.run_tool('clang', *PIC, '-c', 'size.c', '-o', 'size.o').returncode, 0)
        done = self.build('library', 'import area.{area}\nextern "C" type Pt { x: i32 }\n'
                                     'export extern "C" fn mine(p: Pt) -> i32 { return p.x + (area() as i32) }\n', '--foreign-object', 'size.o')
        if done.returncode:
            self.assertIn('error[E325]', done.stdout + done.stderr)
            return
        done = self.run_tool('clang', '-fsyntax-only', self.folder / 'library/module.imports.h')
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_bool_array_that_c_filled_reads_as_true(self):
        (self.folder / 'fill.c').write_text('#include <string.h>\nvoid fill(_Bool *p) { memset(p, 2, 2); }\n')
        self.assertEqual(self.run_tool('clang', *PIC, '-c', 'fill.c', '-o', 'fill.o').returncode, 0)
        self.built('filled', 'import "base:c"\nextern "C" fn fill(p: MutPtr(bool)) -> void;\n'
                             'fn main() {\n    mut b = [2]bool { false, false }\n    unsafe { fill(c.pointer_of(mut b)) }\n'
                             '    let t = [2]bool { true, true }\n    print(b[0] == true, b == t)\n}\n', '--foreign-object', 'fill.o')
        self.assertEqual(self.run_tool(self.folder / 'filled' / PROGRAM_EXE).stdout, 'true true\n')

    def test_imports_that_need_two_records_of_one_name(self):
        for name, kind in (('geo', 'i32'), ('map', 'i64'), ('handle', None)):
            body = f'type Pt {{ x: {kind} }}' if kind else 'type Pt;'
            (self.folder / f'{name}.crk').write_text(f'extern "C" {body}\nextern "C" fn {name}_c(p: Ptr(Pt)) -> i32;\n'
                                                     f'extern "C" fn {name}_first() -> Ptr(Pt);\n'
                                                     f'pub fn {name}() -> i32 {{ unsafe {{ return {name}_c({name}_first()) }} }}\n')
        use = 'export extern "C" fn one() -> i32 { return 1 }\n'
        text = self.refused('clash', 'import geo.{geo}\nimport map.{map}\n' + use)
        self.assertRegex(text, r'map.crk:1:\d+: error\[E325\]: C imports need two different records named Pt, the other one in .*geo.crk:1')
        self.assertNotIn('E325', (lambda done: done.stdout + done.stderr)(self.build('opaque', 'import geo.{geo}\nimport handle.{handle}\n' + use)))

    def test_two_libraries_whose_files_have_one_name(self):
        for name in ('one', 'two'):
            (self.folder / name).mkdir()
            self.built(f'{name}/lib', SHARED.replace('NAME', name), '--library-name', name)
            (self.folder / name / 'lib/module.h').rename(self.folder / name / 'module.h')
        for kind in ('module.so', 'module.c'):
            with self.subTest(kind):
                self.assertEqual(self.host(SHARED_HOST, *(self.folder / name / 'lib' / kind for name in ('one', 'two'))), 'low in one low in two\n')
        for name, problem in (('my-lib', 'is not a C name'), ('1st', 'is not a C name'), ('union', 'is a C keyword'),
                              ('class', 'is a reserved word'), ('read', 'of the C library'), ('uni_x', 'reserved for the runtime')):
            done = self.build('named', SHARED.replace('NAME', 'go'), '--library-name', name)
            self.assertEqual(done.returncode, 1)
            self.assertRegex(done.stderr, f'E325: --library-name {name} .*{problem}')


if __name__ == '__main__': unittest.main()

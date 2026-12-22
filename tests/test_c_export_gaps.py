"""Cases of export extern "C" fn and its C records that an adversarial review found wrong."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.test_c_exports import PIC, PROGRAM_EXE, HOST_EXE, HOST_LIBS, WINDOWS, windows_import_library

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
        done = self.run_tool('clang', '-std=c11', '-O2', '-w', 'host.c', '-o', HOST_EXE, *HOST_LIBS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.run_tool(self.folder / HOST_EXE).returncode, 2)

    def test_usize_storage_matches_native_size_t_and_stays_wide_on_wasm32(self):
        from crank_lang.backends.shared.backend_layouts import SCALARS

        for target, storage in (("arm64-apple-macos11", "size_t"),
                                ("x86_64-apple-macos11", "size_t"),
                                ("wasm32-unknown-unknown", "uint64_t")):
            with self.subTest(target=target):
                source = f'''#define UNI_FREESTANDING 1
#include "c_runtime.h"
#include <stddef.h>
#include <stdint.h>
_Static_assert(_Generic(({SCALARS["usize"].ctype} *)0, {storage} *: 1, default: 0), "usize storage");
_Static_assert(_Generic(({SCALARS["u64"].ctype} *)0, uint64_t *: 1, default: 0), "u64 storage");
'''
                (self.folder / "storage.c").write_text(source)
                done = self.run_tool("clang", "-target", target, "-ffreestanding", "-std=c11",
                                     "-fsyntax-only", "-I", ROOT / "runtime/c", "storage.c")
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_c_stores_are_seen_after_link_time_optimization(self):
        types = {'i64': 'int64_t', 'u64': 'uint64_t', 'usize': 'size_t', 'i32': 'int32_t', 'u32': 'uint32_t'}
        (self.folder / 'set.c').write_text('#include <stddef.h>\n#include <stdint.h>\n' + ''.join(
            f'void set_{ty}({c} *v, size_t n) {{ for (size_t i = 0; i < n; i++) v[i] = 7; }}\n' for ty, c in types.items()))
        for flags in (('-c', '-o', 'set.o'), ('-emit-llvm', '-c', '-o', 'set.bc')):
            done = self.run_tool('clang', '-std=c11', '-O2', *PIC, 'set.c', *flags)
            self.assertEqual(done.returncode, 0, done.stderr)
        source = 'import "base:mem"\nerror Error { include mem.Error }\n' + ''.join(f'extern "C" fn set_{ty}(v: mut []{ty}) -> void;\n'
                         f'fn go_{ty}(v: mut []{ty}) -> {ty} {{ v[0] = 1 unsafe {{ set_{ty}(mut v) }} return v[0] }}\n' for ty in types)
        source += ('fn run() -> Error!void {\n    mut heap = system_allocator()\n' + ''.join(f'    mut {ty}_row = try buffer({ty}, mut heap, 2)\n    print(go_{ty}(mut {ty}_row))\n' for ty in types)
                   + '}\nfn main() { run() catch |_e| { return } }\n')
        # Clang's own LTO inlines the C stores, and needs no tool beyond lld.
        self.built('lto', source, '--release', '--foreign-object', 'set.o')
        whole = self.folder / ('whole.exe' if WINDOWS else 'whole')
        done = self.run_tool('clang', '-std=c11', '-O2', '-flto', '-fuse-ld=lld', '-w', 'lto/module.c', 'set.c', '-o', whole, *HOST_LIBS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.run_tool(whole).stdout.split(), ['7'] * len(types))
        if shutil.which('llvm-bcanalyzer'):  # the compiler pin of --foreign-bitcode reads it
            self.built('bitcode', source, '--release', '--native-lto', 'full', '--foreign-bitcode', 'set.bc')
            self.assertEqual(self.run_tool(self.folder / 'bitcode' / PROGRAM_EXE).stdout.split(), ['7'] * len(types))

    def test_a_field_of_i64_can_be_written(self):
        self.built('out', 'extern "C" type P { a: i64 }\nexport extern "C" fn next(p: P) -> P { mut q = p q.a = 5 return q }\n')
        self.built('program', 'extern "C" type P { a: i64, b: u64, c: usize }\nfn main() {\n    mut q = P { a: 1, b: 2, c: 3 }\n'
                              '    q.a = 9\n    q.b = 8\n    q.c = 7\n    print(q.a, q.b, q.c)\n}\n')
        self.assertIn("uni_usize f_c;", (self.folder / "program/module.c").read_text())
        self.assertEqual(self.run_tool(self.folder / 'program' / PROGRAM_EXE).stdout, '9 8 7\n')
        for backend in ('clang', 'direct'):
            done = self.run_tool(sys.executable, ROOT / 'crank', 'build', 'program.crk', '--target', 'wasm', '--wasm-backend', backend, '-o', backend)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_record_may_have_an_array_field(self):
        self.built('out', 'extern "C" type P { a: [3]u16 }\nexport extern "C" fn last(p: P) -> u16 { return p.a[2] }\n')

    def test_array_fields_agree_on_every_backend(self):
        (self.folder / 'arrays.crk').write_text('''extern "C" type P { x: i16, y: usize }
extern "C" type Q { grid: [2][3]u8, points: [2]P, flags: [2]bool }
export extern "C" fn sum(q: Q) -> i64 {
    mut total: i64 = 0
    for row in q.grid { for cell in row { total += cell as i64 } }
    for p in q.points { total += p.x as i64 }
    if q.flags[1] { total += q.points[1].y as i64 }
    return total
}
test "sum" {
    let grid = [2][3]u8 { [3]u8 { 1, 2, 3 }, [3]u8 { 4, 5, 6 } }
    mut q = Q { grid: grid, points: [2]P { P { x: -1, y: 5 }, P { x: 10, y: 100 } }, flags: [2]bool { false, true } }
    q.points[0].y = 7
    assert_equal(sum(q), 130 as i64)
}
''')
        done = self.run_tool(sys.executable, ROOT / 'crank', 'test', 'arrays.crk', '--backend', 'all')
        self.assertIn('[direct-wasm] 1/1 tests passed', done.stdout, done.stdout + done.stderr)
        (self.folder / 'arrays.crk').rename(self.folder / 'kept.crk')
        self.built('out', (self.folder / 'kept.crk').read_text())
        (self.folder / 'host.c').write_text('''#include "out/module.h"
int main(void) { struct Q q = {{{1, 2, 3}, {4, 5, 6}}, {{-1, 5}, {10, 100}}, {false, true}}; return sum(q) != 130; }
''')
        library = (windows_import_library(self.folder / 'out/module.so', self.folder, 'array.dll', ['sum']),) if WINDOWS else ('out/module.so', '-Wl,-rpath,out')
        done = self.run_tool('clang', '-std=c11', 'host.c', *library, '-o', HOST_EXE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.run_tool(self.folder / HOST_EXE).returncode, 0)

    def test_a_foreign_header_with_another_field_type_is_refused(self):
        (self.folder / 'old.h').write_text('#include <stdint.h>\nstruct P { float a; };\nint32_t get(struct P);\n')
        done = self.build('out', 'extern "C" type P { a: i32 }\nexport extern "C" fn get(p: P) -> i32 { return p.a }\n',
                          '--foreign-header', 'old.h')
        self.assertIn('E213', done.stdout + done.stderr)

    def test_two_module_headers_may_share_records(self):
        shared = 'extern "C" type P { a: [2]i64 }\nerror Bad { Low }\nexport extern "C" fn NAME(p: P) -> Bad!P { if p.a[0] < 0 { fail Bad.Low } return p }\n'
        self.built('one', shared.replace('NAME', 'first'))
        self.built('two', shared.replace('NAME', 'second'))
        self.built('three', shared.replace('NAME', 'third').replace('[2]i64', '[2]u64'))
        for compiler, standard, suffix in (('clang', '-std=c11', 'c'), ('clang++', '-std=c++17', 'cpp'), ('gcc', '-std=c11', 'c'), ('g++', '-std=c++17', 'cpp')):
            if not shutil.which(compiler): continue
            with self.subTest(compiler=compiler):
                host = self.folder / f'host.{suffix}'
                host.write_text('#include "one/module.h"\n#include "two/module.h"\n'
                                'int32_t go(struct P p) { return first(p, &p) + second(p, &p) + one_Bad_Low + two_Bad_Low; }\n')
                done = self.run_tool(compiler, standard, '-fsyntax-only', host)
                self.assertEqual(done.returncode, 0, done.stderr)
                host.write_text('#include "one/module.h"\n#include "three/module.h"\n')
                self.assertIn('redefinition', self.run_tool(compiler, standard, '-fsyntax-only', host).stderr)

    def test_two_module_headers_fit_in_one_file(self):
        self.built('one', 'export extern "C" fn first(a: i32) -> i32 { return a }\n')
        self.built('two', 'export extern "C" fn second(a: i32) -> i32 { return a }\n')
        (self.folder / 'host.c').write_text('#include "one/module.h"\n#include "two/module.h"\nint32_t go(void) { return first(1) + second(2); }\n')
        done = self.run_tool('clang', '-std=c11', '-fsyntax-only', 'host.c')
        self.assertEqual(done.returncode, 0, done.stderr)

    @unittest.skipUnless(shutil.which('g++'), 'G++ is required')
    def test_the_header_of_a_program_with_imports_is_cxx(self):
        (self.folder / 'c.c').write_text('int twice(int a) { return 2 * a; }\n')
        self.assertEqual(self.run_tool('clang', *PIC, '-c', 'c.c', '-o', 'c.o').returncode, 0)
        self.built('out', 'extern "C" type P { a: i32 }\nextern "C" fn twice(a: i32) -> i32;\n'
                   'export extern "C" fn get(p: P) -> i32 { unsafe { return twice(p.a) } }\n', '--foreign-object', 'c.o')
        (self.folder / 'host.cpp').write_text('#include "out/module.h"\nint go(P p) { return get(p); }\n')
        done = self.run_tool('g++', '-fsyntax-only', 'host.cpp')
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == '__main__':
    unittest.main()

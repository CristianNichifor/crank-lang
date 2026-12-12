"""export extern "C" fn: other languages call a Crank library by its own symbols, without a C shim."""
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')

CHECKSUM = '''export extern "C" fn checksum(data: []u8) -> u32 {
    mut low: u32 = 1
    mut high: u32 = 0
    for byte in data {
        low = (low + (byte as u32)) % 65521
        high = (high + low) % 65521
    }
    return high * 65536 + low
}

test "known value" { assert_eq(checksum("Wikipedia"), 300286872 as u32) }
'''

BORDER = '''extern "C" type Point { x: f64, y: f64 }

export extern "C" fn flip(p: Point) -> Point { return Point { x: p.y, y: p.x } }

export extern "C" fn scale(points: mut []Point, int: f64) {
    for mut p in points { p.x = p.x * int }
}

export extern "C" fn small(a: i8, b: u16, c: bool, d: usize, e: i16) -> i16 {
    if c { return (a as i16) + e }
    return (b as i16) + (d as i16)
}

export extern "C" fn total(values: []i16, other: []usize) -> i64 {
    mut sum: i64 = 0
    for v in values { sum += v as i64 }
    for v in other { sum += v as i64 }
    return sum
}

export extern "C" fn clear(data: mut []u8) { for mut b in data { b = 0 } }

export extern "C" fn is_even(n: u8) -> bool { return n % 2 == 0 }

test "border" {
    let q = flip(Point { x: 1.0, y: 2.0 })
    assert(q.x == 2.0)
    assert_eq(small(-3, 4, true, 5, 9), 6 as i16)
    mut bytes = [3]u8 { 1, 2, 3 }
    clear(mut bytes[0..3])
    assert(bytes[2] == 0)
    assert(is_even(4))
}
'''

BORDER_HOST = '''#include <stdio.h>
#include "module.h"
int main(void) {
    struct Point ps[2] = {{1, 2}, {3, 4}};
    int16_t v[3] = {1, -2, 5}; size_t w[2] = {10, 20}; uint8_t b[2] = {7, 8};
    scale(ps, 2, 3.0);
    struct Point q = flip(ps[1]);
    clear(b, 2); clear(0, 0);
    printf("%g %g %g %d %d %lld %d%d %d%d\\n", ps[0].x, q.x, q.y, small(-3, 4, true, 5, 9), small(-3, 4, false, 5, 9),
           (long long)total(v, 3, w, 2), b[0], b[1], is_even(4), is_even(5));
    return 0;
}
'''

HOSTS = {
    'h.c': '''#include <stdio.h>
#include "module.h"
int main(void) { printf("%08x\\n", checksum((const uint8_t *)"Wikipedia", 9)); return 0; }
''',
    'h.cpp': '''#include <cstdio>
#include <string_view>
#include "module.h"
int main() { std::string_view s = "Wikipedia"; printf("%08x\\n", checksum(reinterpret_cast<const uint8_t *>(s.data()), s.size())); }
''',
    'h.rs': '''unsafe extern "C" { fn checksum(p: *const u8, n: usize) -> u32; }
fn main() { let s = b"Wikipedia"; println!("{:08x}", unsafe { checksum(s.as_ptr(), s.len()) }); }
''',
    'h.zig': '''const std = @import("std");
extern fn checksum(p: [*]const u8, n: usize) u32;
pub fn main() void { const s = "Wikipedia"; std.debug.print("{x:0>8}\\n", .{checksum(s, s.len)}); }
''',
    'h.py': '''import ctypes, sys
f = ctypes.CDLL(sys.argv[1]).checksum
f.argtypes, f.restype = [ctypes.c_char_p, ctypes.c_size_t], ctypes.c_uint32
print(f"{f(b'Wikipedia', 9):08x}")
''',
}

GO_HOST = '''package main

/*
#cgo CFLAGS: -I%(out)s
#cgo LDFLAGS: %(out)s/module.so -Wl,-rpath,%(out)s
#include "module.h"
*/
import "C"
import ("fmt"; "unsafe")

func main() {
	s := []byte("Wikipedia")
	fmt.Printf("%%08x\\n", uint32(C.checksum((*C.uint8_t)(unsafe.Pointer(&s[0])), C.size_t(len(s)))))
}
'''


def no_core():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class CExportTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.out = self.root / 'out'

    def run_tool(self, *command, **options):
        return subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=300, cwd=self.root,
                              preexec_fn=no_core, **options)

    def crank(self, *arguments, status=0):
        done = self.run_tool(sys.executable, ROOT / 'crank', *arguments)
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def source(self, text, name='main.crk'):
        path = self.root / name
        path.write_text(text)
        return path

    def build(self, text, *options, status=0):
        return self.crank('build', self.source(text), '--target', 'native', '-o', self.out, *options, status=status)

    def rejected(self, text, code, message):
        found = self.crank('check', self.source(text), status=1)
        self.assertIn(f'error[{code}]', found)
        self.assertIn(message, found)


@unittest.skipUnless(CLANG, 'needs clang')
class HostTests(CExportTestCase):
    """The same library from each language whose tool chain is installed."""
    def host(self, name, *command, tool, **options):
        if not shutil.which(tool): self.skipTest(f'needs {tool}')
        self.build(CHECKSUM)
        self.source(HOSTS[name], name)
        built = self.run_tool(*command, **options)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.prints(self.root / 'host')

    def prints(self, *command):
        done = self.run_tool(*command)
        self.assertEqual((done.returncode, (done.stdout + done.stderr).strip()), (0, '11e60398'))

    def library(self):
        return self.out / 'module.so', f'-Wl,-rpath,{self.out}'

    def test_c(self):
        self.host('h.c', 'clang', '-std=c11', '-Wall', '-Werror', f'-I{self.out}', 'h.c', *self.library(), '-o', 'host', tool='clang')

    def test_gcc_compiles_the_emitted_c(self):
        self.host('h.c', 'gcc', '-std=c11', '-O2', f'-I{self.out}', 'h.c', self.out / 'module.c', '-lm', '-o', 'host', tool='gcc')

    def test_cpp(self):
        self.host('h.cpp', 'clang++', '-std=c++17', '-Wall', '-Werror', f'-I{self.out}', 'h.cpp', *self.library(), '-o', 'host', tool='clang++')

    def test_rust(self):
        self.host('h.rs', 'rustc', '--edition', '2024', 'h.rs', '-o', 'host', '-C', f'link-arg={self.out}/module.so',
                  '-C', f'link-arg=-Wl,-rpath,{self.out}', tool='rustc')

    def test_zig(self):
        self.host('h.zig', 'zig', 'build-exe', 'h.zig', self.out / 'module.so', '-lc', '-rpath', self.out, '-femit-bin=host', tool='zig',
                  env={**os.environ, 'ZIG_GLOBAL_CACHE_DIR': str(self.root / 'zg'), 'ZIG_LOCAL_CACHE_DIR': str(self.root / 'zl')})

    def test_go(self):
        if not shutil.which('go'): self.skipTest('needs go')
        self.build(CHECKSUM)
        (self.root / 'go.mod').write_text('module host\n\ngo 1.21\n')
        self.source(GO_HOST % {'out': self.out}, 'main.go')
        built = self.run_tool('go', 'build', '-o', 'host', '.', env={
            **os.environ, 'GOCACHE': str(self.root / 'gocache'), 'CGO_ENABLED': '1', 'GOFLAGS': '', 'GOTOOLCHAIN': 'local'})
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.prints(self.root / 'host')

    def test_python(self):
        self.build(CHECKSUM)
        self.prints(sys.executable, self.source(HOSTS['h.py'], 'h.py'), self.out / 'module.so')


@unittest.skipUnless(CLANG, 'needs clang')
class BorderTests(CExportTestCase):
    def compile_host(self, text, *inputs):
        self.source(text, 'host.c')
        built = self.run_tool('clang', '-std=c11', '-Wall', '-Werror', f'-I{self.out}', 'host.c', *inputs, self.out / 'module.so',
                              f'-Wl,-rpath,{self.out}', '-o', 'host')
        self.assertEqual(built.returncode, 0, built.stderr)
        return self.run_tool(self.root / 'host')

    def test_records_small_integers_and_mut_slices(self):
        for options in ((), ('--release',)):
            with self.subTest(options=options):
                self.build(BORDER, *options)
                done = self.compile_host(BORDER_HOST)
                self.assertEqual((done.returncode, done.stdout), (0, '3 4 9 6 9 34 00 10\n'), done.stderr)

    def test_header(self):
        self.build(BORDER)
        header = (self.out / 'module.h').read_text()
        self.assertIn('struct Point { double x; double y; };', header)
        self.assertIn('void scale(struct Point *points, size_t points_len, double int_);', header)
        self.assertIn('int16_t small(int8_t a, uint16_t b, bool c, size_t d, int16_t e);', header)
        self.assertIn('int64_t total(const int16_t *values, size_t values_len, const size_t *other, size_t other_len);', header)
        self.assertNotIn('uni_', header)

    def test_the_border_file_under_crank_test(self):
        self.assertIn('[direct-wasm] 1/1 tests passed', self.crank('test', self.source(BORDER), '--backend', 'all'))

    def test_no_trap_makes_a_valid_pointer_the_callers_obligation(self):
        source = '''export extern "C" fn first(data: []u8, other: u8) -> u8 {
    for byte in data { return byte }
    return other
}
'''
        self.build(source, '--no-trap', '--release')
        self.assertIn('/* Built with --no-trap: a null pointer', (self.out / 'module.h').read_text())
        self.assertNotIn('!a0', (self.out / 'module.c').read_text())
        done = self.compile_host('#include "module.h"\nint main(void) { return first((const uint8_t *)"\\3", 1, 9) + first(0, 0, 4) - 7; }\n')
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_freestanding_object_and_header(self):
        source = '''extern "C" type Pair { count: usize, ok: bool }

export extern "C" fn swap(p: Pair, other: []usize) -> Pair {
    for n in other { return Pair { count: n, ok: p.ok } }
    return p
}
'''
        for options in ((), ('--no-trap',)):
            with self.subTest(options=options):
                self.build(source, '--profile', 'freestanding', '--release', *options)
                self.source('#include "module.h"\nint main(void) { size_t n = 7; struct Pair p = {1, true};\n'
                            '    return !(swap(p, &n, 1).count == 7 && swap(p, 0, 0).count == 1 && swap(p, 0, 0).ok); }\n', 'host.c')
                built = self.run_tool('clang', '-std=c11', '-Wall', '-Werror', f'-I{self.out}', 'host.c', self.out / 'module.o', '-o', 'host')
                self.assertEqual(built.returncode, 0, built.stderr)
                self.assertEqual(self.run_tool(self.root / 'host').returncode, 0)

    def test_a_null_pointer_with_a_length_traps(self):
        host = '#include "module.h"\nint main(void) { checksum(0, 0); checksum(0, 4); return 0; }\n'
        for options, message in (((), 'error[R012]: data is null but its length is not 0'), (('--release',), '')):
            with self.subTest(options=options):
                self.build(CHECKSUM, *options)
                done = self.compile_host(host)
                self.assertIn(done.returncode, (-signal.SIGILL, -signal.SIGTRAP))
                self.assertIn(message, done.stderr)

    def test_calling_back_during_a_foreign_call_traps(self):
        self.source('int twice(int);\nint outside(int n) { return n ? twice(n) : 0; }\n', 'outside.c')
        self.assertEqual(self.run_tool('clang', '-fPIC', '-c', 'outside.c').returncode, 0)
        self.build('''extern "C" fn outside(n: i32) -> i32;
export extern "C" fn twice(n: i32) -> i32 { return n * 2 }
export extern "C" fn enter(n: i32) -> i32 { unsafe { return outside(n) } }
''', '--foreign-object', self.root / 'outside.o')
        host = '#include "module.h"\nint main(void) { return enter(%d) + twice(4) - 8; }\n'
        self.assertEqual(self.compile_host(host % 0).returncode, 0)
        self.assertIn(self.compile_host(host % 1).returncode, (-signal.SIGILL, -signal.SIGTRAP))

    def test_an_export_of_an_imported_module(self):
        self.source('export extern "C" fn twice(n: i32) -> i32 { return n * 2 }\n', 'lib.crk')
        self.build('import lib.{twice}\nexport extern "C" fn four(n: i32) -> i32 { return twice(twice(n)) }\n')
        done = self.compile_host('#include "module.h"\nint main(void) { return four(1) + twice(1) - 6; }\n')
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_foreign_header(self):
        header = self.source('#include <stddef.h>\n#include <stdint.h>\nuint32_t checksum(const uint8_t *p, size_t n);\n', 'old.h')
        self.build(CHECKSUM, '--foreign-header', header)
        self.assertTrue((self.out / 'module.so').is_file())
        header.write_text('#include <stddef.h>\n#include <stdint.h>\nuint32_t checksum(const uint8_t *p, int n);\n')
        self.assertIn('checksum is declared with a different signature in the header',
                      self.build(CHECKSUM, '--foreign-header', header, status=1))
        header.write_text('struct Point { double y; double x; };\n')
        self.assertIn('Point.x offset differs from the header', self.build(BORDER, '--foreign-header', header, status=1))


class SignatureTests(CExportTestCase):
    def test_types_without_a_c_form(self):
        for parameters, result, message in (
                ('flags: []bool', '', 'C export parameter flags'), ('s: str', '', 'C export parameter s'),
                ('b: Buffer(u8)', '', 'C export parameter b'), ('n: mut i32', '', 'C export parameter n: mut i32'),
                ('n: i32', '-> !i32', 'C export result'), ('d: []u8', '-> []u8', 'C export result'),
                ('comptime T: Type', '', 'no comptime parameters')):
            with self.subTest(parameters=parameters, result=result):
                self.rejected(f'export extern "C" fn f({parameters}) {result} {{ while true {{}} }}\n', 'E325', message)

    def test_symbols(self):
        for name in ('uni_x', 'short', 'crank_x'):
            with self.subTest(name=name):
                self.rejected(f'export extern "C" fn {name}() {{ }}\n', 'E325', f'Reserved or invalid C symbol {name}')
        for name, clash in (('short', 'a C keyword'), ('class', 'C or C++'), ('NULL', 'C or C++'), ('write', 'the C library'),
                            ('malloc', 'the C library'), ('pthread_mine', 'the C library')):
            with self.subTest(name=name):
                self.rejected(f'export extern "C" fn {name}() {{ }}\n', 'E325', clash)
        self.source('export extern "C" fn f() { }\npub fn g() { }\n', 'lib.crk')
        self.rejected('import lib.{g}\nexport extern "C" fn f() { g() }\n', 'E210', 'C symbol f is declared twice')

    def test_a_body_without_export_stays_a_callback(self):
        self.rejected('extern "C" fn f(d: []u8) { }\n', 'E215', '')


class MigrationTests(CExportTestCase):
    OLD = 'export fn add(a: i32, b: i32) -> i32 { return a + b }\n\n// keep\npub fn short(n: i32) -> i32 { return n }\n'

    @unittest.skipUnless(CLANG, 'needs clang')
    def test_export_fn_still_works_and_warns(self):
        found = self.build(self.OLD)
        self.assertIn('error[E819]: export fn add creates the C symbol uni_add and 1 more; this is deprecated', found)
        self.assertIn('int32_t uni_add(int32_t arg0, int32_t arg1);', (self.out / 'module.h').read_text())
        self.assertNotIn('E819', self.build(self.OLD, '--no-deprecations'))
        self.assertNotIn('E819', self.build(CHECKSUM))

    def test_fix(self):
        path = self.source(self.OLD)
        self.assertIn('+export extern "C" fn add', self.crank('fix', 'c-exports', path, '--diff'))
        self.crank('fix', 'c-exports', path, '--check', status=1)
        self.assertEqual(path.read_text(), self.OLD)
        self.assertIn('short: E325', self.crank('fix', 'c-exports', path))
        self.assertEqual(path.read_text(), self.OLD.replace('export fn add', 'export extern "C" fn add'))
        self.crank('fix', 'c-exports', path, '--check')
        self.crank('build', path, '--target', 'wasm', '--wasm-backend', 'direct', '-o', self.out)
        binary = (self.out / 'module.wasm').read_bytes()
        self.assertIn(b'\x03add\x00', binary)  # still an export, under its own name
        self.assertIn(b'\x09uni_short\x00', binary)
        self.assertIn('not a file', self.crank('fix', 'c-exports', self.root, status=1))


if __name__ == '__main__':
    unittest.main()

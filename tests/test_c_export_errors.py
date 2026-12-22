"""Typed errors through export extern "C" fn: a code, the value through out, and the message of a code."""
import importlib.util
import json
import os
import shutil
import struct
import sys
import unittest

from tests.test_c_exports import CLANG, HOST_EXE, ROOT, TRAP_CODES, BorderTests, CExportTestCase
from tests.test_c_exports_wasm import BACKENDS

SOURCE = '''error DigitError { Empty, BadDigit = "not a decimal digit" }
error ParseError { include DigitError, TooLarge = "the number does not fit" }
extern "C" type Span { count: usize, first: u8, half: f32 }

fn digit(byte: u8) -> DigitError!u32 {
    if byte < 48 or byte > 57 { fail DigitError.BadDigit }
    return (byte - 48) as u32
}

export extern "C" fn parse_number(text: []u8) -> ParseError!u32 {
    if text.len == 0 { fail ParseError.Empty }
    mut value: u32 = 0
    for byte in text {
        let next = try digit(byte)
        if value > 99999999 { fail ParseError.TooLarge }
        value = value * 10 + next
    }
    return value
}

export extern "C" fn measure(text: []u8) -> ParseError!Span {
    if text.len == 0 { fail ParseError.Empty }
    return Span { count: text.len, first: text[0], half: 0.5 }
}

export extern "C" fn verify(text: []u8) -> ParseError!void {
    let _n = try parse_number(text)
}

export extern "C" fn even(n: i32) -> DigitError!bool {
    if n < 0 { fail DigitError.BadDigit }
    return n % 2 == 0
}

test "errors" {
    assert_equal(parse_number("42") catch 0, 42 as u32)
    assert_equal(parse_number("4x") catch |e| { assert(e == ParseError.BadDigit) return }, 0 as u32)
}
'''

HOST = '''#include <stdio.h>
#include "module.h"
static const uint8_t *t(const char *s) { return (const uint8_t *)s; }
int main(void) {
    uint32_t n = 7; struct Span s = {1, 2, 3}; bool even_ = false;
    int32_t a = parse_number(t("420"), 3, &n); printf("%d %u\\n", a, n);
    a = parse_number(t("4x"), 2, &n); printf("%d %u %s\\n", a, n, main_ParseError_message(a));
    a = parse_number(0, 0, &n); printf("%d %u %s\\n", a, n, main_ParseError_message(a));
    a = parse_number(t("1234567890123"), 13, &n); printf("%d %d %s\\n", a, a == main_ParseError_TooLarge, main_ParseError_message(a));
    a = measure(0, 0, &s); printf("%d %d\\n", a, (int)s.count);
    a = measure(t("abc"), 3, &s); printf("%d %d %d %g\\n", a, (int)s.count, s.first, s.half);
    printf("%d %d\\n", verify(t("1"), 1), verify(t("x"), 1));
    a = even(4, &even_); printf("%d %d %d\\n", a, even_, even(-1, &even_));
    printf("%s %s %s\\n", main_ParseError_message(0), main_ParseError_message(-1), main_ParseError_message(4));
    return 0;
}
'''
EXPECTED = '''0 420
2 420 not a decimal digit
1 420 DigitError.Empty
3 1 the number does not fit
1 1
0 3 97 0.5
0 2
0 1 2
success unknown error unknown error
'''


@unittest.skipUnless(CLANG, 'needs clang')
class NativeErrorTests(CExportTestCase):
    compile_host = BorderTests.compile_host

    def test_codes_values_and_messages(self):
        for options in ((), ('--release',)):
            with self.subTest(options=options):
                self.build(SOURCE, *options)
                done = self.compile_host(HOST, 'parse_number', 'measure', 'verify', 'even', 'main_ParseError_message')
                self.assertEqual((done.returncode, done.stdout), (0, EXPECTED), done.stderr)

    def test_header(self):
        self.build(SOURCE)
        header = (self.out / 'module.h').read_text()
        self.assertIn('enum main_ParseError { main_ParseError_success = 0, main_ParseError_Empty = 1, main_ParseError_BadDigit = 2, main_ParseError_TooLarge = 3 };', header)
        self.assertIn('int32_t parse_number(const uint8_t *text, size_t text_len, uint32_t *out);', header)
        self.assertIn('int32_t verify(const uint8_t *text, size_t text_len);', header)
        if shutil.which('clang++'):
            self.source('#include "module.h"\nint main() { uint32_t n; return parse_number(nullptr, 0, &n) - main_ParseError_Empty; }\n', 'h.cpp')
            built = self.run_tool('clang++', '-std=c++17', '-Wall', '-Werror', f'-I{self.out}', 'h.cpp',
                                  *self.library('parse_number'), '-o', HOST_EXE)
            self.assertEqual(built.returncode, 0, built.stderr)
            self.assertEqual(self.run_tool(self.root / HOST_EXE).returncode, 0)

    def test_a_null_out_traps(self):
        self.build(SOURCE)
        done = self.compile_host('#include "module.h"\nint main(void) { return parse_number((const uint8_t *)"1", 1, 0); }\n', 'parse_number')
        self.assertIn(done.returncode, TRAP_CODES)
        self.assertIn('error[R012]: the pointer for the result is null', done.stderr)

    def test_foreign_header(self):
        header = self.source('#include <stddef.h>\n#include <stdint.h>\n'
                             'struct Span { size_t count; uint8_t first; float half; };\nint parse_number(const uint8_t *, size_t, uint32_t *);\n', 'old.h')
        self.build(SOURCE, '--foreign-header', header)
        header.write_text('#include <stdint.h>\n')
        self.assertIn('struct Span is not defined in the header', self.build(SOURCE, '--foreign-header', header, status=1))

    def test_freestanding(self):
        self.build(SOURCE.split('test ')[0], '--profile', 'freestanding', '--release')
        self.source('#include "module.h"\nint main(void) { uint32_t n; return parse_number((const uint8_t *)"9", 1, &n) + (int)n - 9; }\n', 'f.c')
        built = self.run_tool('clang', f'-I{self.out}', 'f.c', self.out / 'module.o', '-o', HOST_EXE)
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(self.run_tool(self.root / HOST_EXE).returncode, 0)

    def test_the_border_file_under_crank_test(self):
        self.assertIn('[direct-wasm] 1/1 tests passed', self.crank('test', self.source(SOURCE), '--backend', 'all'))


NODE = '''import {readFile} from 'node:fs/promises';
import {instantiate} from '%(root)s/runtime/js/wasm-runtime.mjs';
const {exports: e} = await instantiate(await readFile(process.argv[2]));
const at = e.crank_alloc(64), out = at + 32, view = () => new DataView(e.memory.buffer);
const put = text => { new Uint8Array(e.memory.buffer, at, 32).set(new TextEncoder().encode(text)); return [at, text.length]; };
const text = at => { const b = new Uint8Array(e.memory.buffer, at); return new TextDecoder().decode(b.slice(0, b.indexOf(0))); };
const n = () => view().getUint32(out, true);
const line = (...parts) => console.log(parts.join(' '));
let a = e.parse_number(...put('420'), out); line(a, n());
a = e.parse_number(...put('4x'), out); line(a, n(), text(e.main_ParseError_message(a)));
a = e.parse_number(0, 0, out); line(a, n(), text(e.main_ParseError_message(a)));
a = e.parse_number(...put('1234567890123'), out); line(a, a === 3 ? 1 : 0, text(e.main_ParseError_message(a)));
view().setBigUint64(out, 1n, true);
a = e.measure(0, 0, out); line(a, view().getBigUint64(out, true));
a = e.measure(...put('abc'), out); line(a, view().getBigUint64(out, true), view().getUint8(out + 8), view().getFloat32(out + 12, true));
line(e.verify(...put('1')), e.verify(...put('x')));
a = e.even(4, out); line(a, view().getUint8(out), e.even(-1, out));
line(...[0, -1, 4].map(code => text(e.main_ParseError_message(code))));
try { e.parse_number(...put('1'), 0); line('no trap'); } catch (error) { line(error.message); }
'''


class WasmErrorTests(CExportTestCase):
    def setUp(self):
        super().setUp()
        if os.environ.get("CRANK_WASMTIME_BINDINGS"):
            self.assertEqual(BACKENDS, ("direct", "clang"))
            self.assertIsNotNone(shutil.which("wasm-ld"))

    def wasm(self, text, backend):
        self.crank('build', self.source(text), '--target', 'wasm', *(['--wasm-backend', 'direct'] if backend == 'direct' else []),
                   '-o', self.out)
        return self.out / 'module.wasm'

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_node_sees_what_c_sees(self):
        host = self.source(NODE % {'root': ROOT.as_uri()}, 'host.mjs')
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                done = self.run_tool('node', host, self.wasm(SOURCE, backend))
                self.assertEqual(done.returncode, 0, done.stderr)
                *lines, trap = done.stdout.splitlines(keepends=True)
                self.assertEqual(''.join(lines), EXPECTED)
                self.assertIn('error[R012]: the pointer for the result is null', trap)

    def test_wasmtime(self):
        # The Windows runner installs its pinned wheel outside site-packages.
        # Keep that dependency local to this host, even under pytest-xdist.
        bindings = os.environ.get("CRANK_WASMTIME_BINDINGS")
        if bindings:
            host = """import sys
sys.path[:0] = sys.argv[1:]
from tests.test_c_export_errors import WasmErrorTests
WasmErrorTests("check_wasmtime").debug()
"""
            done = self.run_tool(sys.executable, "-I", "-S", "-c", host, bindings, ROOT)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            return
        if not importlib.util.find_spec("wasmtime"):
            self.skipTest("needs the wasmtime Python bindings")
        self.check_wasmtime()

    def check_wasmtime(self):
        import wasmtime
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                store = wasmtime.Store()
                module = wasmtime.Module.from_file(store.engine, str(self.wasm(SOURCE, backend)))
                e = wasmtime.Instance(store, module, []).exports(store)
                at = e['crank_alloc'](store, 64)
                e['memory'].write(store, b'99', at)
                self.assertEqual(e['parse_number'](store, at, 2, at + 16), 0)
                self.assertEqual(e['memory'].read(store, at + 16, at + 20), struct.pack('<I', 99))
                self.assertEqual(e['parse_number'](store, at, 0, at + 16), 1)
                message = e['main_ParseError_message'](store, 2)
                self.assertEqual(e['memory'].read(store, message, message + 20), b'not a decimal digit\0')

    def test_void_results_need_no_memory_helpers(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                binary = self.wasm('error Bad { Negative }\nexport extern "C" fn check(n: i32) -> Bad!void { if n < 0 { fail Bad.Negative } }\n', backend)
                self.assertNotIn(b'crank_alloc', binary.read_bytes())
                self.assertEqual(json.loads((self.out / 'module.json').read_text())['check']['return'], 'Bad!void')


class ErrorSignatureTests(CExportTestCase):
    def test_results_without_a_c_form(self):
        self.rejected('export extern "C" fn f(n: i32) -> !i32 { return n }\n', 'E316', 'names its error enum')
        self.rejected('error E { A }\nexport extern "C" fn f(n: i32) -> E![]u8 { fail E.A }\n', 'E325', 'C export result []u8')

    def test_names(self):
        self.rejected('error E { A, message }\nexport extern "C" fn f() -> E!void { fail E.A }\n', 'E325', 'E.message has the C name main_E_message, which the message function of E has too')
        self.rejected('error E { A }\nexport extern "C" fn f() -> E!void { fail E.A }\nexport extern "C" fn main_E_message() { }\n',
                      'E325', 'C symbol main_E_message is also the message function of E')
        self.rejected('error E { A }\nextern "C" fn main_E_A() -> i32;\nexport extern "C" fn f() -> E!void { fail E.A }\n',
                      'E325', 'E.A has the C name main_E_A, which the import main_E_A has too')
        self.rejected('error A { B_C }\nerror A_B { C }\nexport extern "C" fn f() -> A!void { fail A.B_C }\nexport extern "C" fn g() -> A_B!void { fail A_B.C }\n',
                      'E325', 'A_B.C has the C name main_A_B_C, which A.B_C has too')
        self.rejected('extern "C" type main_E { a: i32 }\nerror E { A }\nexport extern "C" fn f(p: main_E) -> E!void { fail E.A }\n',
                      'E325', 'the record main_E has the C name main_E, which the error enum E')
        self.source('pub error E { B }\nexport extern "C" fn g() -> E!void { fail E.B }\n', 'lib.crk')
        self.rejected('import lib.{g}\nerror E { A }\nexport extern "C" fn f() -> E!void { fail E.A }\n', 'E325', 'two error enums named E')


if __name__ == '__main__':
    unittest.main()

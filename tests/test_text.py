"""Owned validated text.Text (docs/reference/operational-contract.md section 12)."""
import ctypes
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Cell, Interpreter
from test_utf8 import accepted, scalar_vectors
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
IMPORT = 'import "core:text"\n'

# Both constructors classify the same bounded bytes; sentinels around the slice
# expose reads past it. 1 valid, 0 invalid, negative values are contract faults.
PROBE = IMPORT + """import "core:utf8"
import "base:mem"
pub error Error { include text.Error, include utf8.Error, include mem.Error }

fn check(t: mut text.Text, wire: []u8) -> Error!i32 {
    if text.len(mut t) != wire.len { return -10 }
    if !text.eq_slice(mut t, wire) { return -11 }
    mut i: usize = 0
    while i < wire.len {
        if (try text.byte_at(mut t, i)) != wire[i] { return -13 }
        i += 1
    }
    if (text.byte_at(mut t, wire.len) catch 0) != 0 { return -14 }
    return 1
}
fn sliced(wire: []u8) -> Error!i32 {
    mut heap = system_allocator()
    mut t = try text.from_slice(mut heap, wire)
    return check(mut t, wire) catch -12
}
fn consumed(wire: []u8) -> Error!i32 {
    mut heap = system_allocator()
    mut owned = try buffer_reserve(u8, mut heap, wire.len)
    for b in wire { try buffer_push(mut owned, b) }
    mut t = try text.from_bytes(move owned)
    let result = check(mut t, wire) catch -12
    let back = text.into_bytes(move t)
    if back.len != wire.len { return -22 }
    return result
}
export extern "C" fn probe(word: u32, length: usize) -> i32 {
    if length > 4 { return -2 }
    let bytes = [6]u8 {
        255, (word & 255) as u8, ((word >> 8) & 255) as u8,
        ((word >> 16) & 255) as u8, (word >> 24) as u8, 255
    }
    let wire = bytes[1..1+length]
    // Every failure here is invalid UTF-8: neither constructor may fail otherwise.
    let a = sliced(wire) catch 0
    if live_allocations() != 0 { return -3 }
    let b = consumed(wire) catch 0
    if live_allocations() != 0 { return -4 }
    if a != b { return -5 }
    return a
}
fn main() {}
"""

# On a three-page instance a 90000-byte input fits once but cannot be copied, so a valid
# from_slice reports allocation failure and an invalid one must report invalid
# UTF-8 without trying to allocate. The source survives intact either way, and
# repeated calls on one instance recover to zero live owners.
BUDGET = IMPORT + """import "core:utf8"
import "base:mem"
pub error ProgramError { include text.Error, include utf8.Error, include mem.Error }

fn invalid() -> text.Error!void { fail text.Error.InvalidUtf8 }
fn oom() -> text.Error!void { fail text.Error.OutOfMemory }
fn adopt(source: Buffer(u8)) -> text.Error!text.Text { return try text.from_bytes(move source) }
fn status(r: text.Error!text.Text) -> text.Error!void {
    let t = try move r
    return
}
fn run(bad: bool) -> ProgramError!i32 {
    mut heap = system_allocator()
    mut big = try buffer_fill(mut heap, 90000, 65 as u8)
    if bad { big[89999] = 255 }
    let result = status(text.from_slice(mut heap, view(big)))
    if live_allocations() != 1 { return -1 }
    if bad and result != invalid() { return -2 }
    if !bad and result != oom() { return -3 }
    if big.len != 90000 or big[0] != 65 { return -8 }
    if bad {
        if status(adopt(move big)) != invalid() { return -4 }
    } else {
        mut t = try text.from_bytes(move big)
        if text.len(mut t) != 90000 { return -6 }
        if (try text.byte_at(mut t, 89999)) != 65 { return -9 }
    }
    if live_allocations() != 0 { return -7 }
    return 1
}
export extern "C" fn valid() -> i32 { return run(false) catch -100 }
export extern "C" fn malformed() -> i32 { return run(true) catch -100 }
fn main() {}
"""


class TextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.vectors = [(int.from_bytes(w, 'little'), len(w), int(accepted(w))) for w in scalar_vectors()]

    def source(self, text, name='main.crk'):
        path = self.folder / name
        path.write_text(text)
        return checked(path)

    def rejected(self, body, codes=('E206',)):
        with self.assertRaises(Fault, msg=body) as caught:
            self.source(IMPORT + body, 'reject.crk')
        self.assertIn(caught.exception.diagnostic.code, codes, caught.exception.diagnostic.message)

    def test_strict_oracle_interpreter_and_native(self):
        ir = self.source(PROBE, 'probe.crk')
        vm = Interpreter(ir, limit=50000000)
        fn = ir.functions[ir.exports['probe']]
        out = self.folder / 'native-probe'
        _, manifest = build(ir, out, optimize=True, target='native')
        native = getattr(ctypes.CDLL(str(out / 'module.so')), manifest['probe']['symbol'])
        native.argtypes = [ctypes.c_uint32, ctypes.c_uint64]
        native.restype = ctypes.c_int32
        for word, length, expected in self.vectors:
            result = vm.invoke(fn, {'word': Cell(word), 'length': Cell(length)})
            self.assertEqual((result, native(word, length)), (expected, expected), (hex(word), length))
        self.assertEqual(vm.live, 0)

    def test_oracle_sample_on_both_guests(self):
        ir = self.source(PROBE, 'probe-wasm.crk')
        sample = self.vectors[::7]
        expected = [{'value': str(e)} for _, _, e in sample]
        for engine in ('clang', 'direct'):
            with self.subTest(engine=engine):
                out = self.folder / ('probe-' + engine)
                if engine == 'clang':
                    build(ir, out, target='wasm', optimize=True)
                else:
                    build_direct(ir, out)
                cases = [('probe', [w, n]) for w, n, _ in sample]
                self.assertEqual(scalar.DirectWasmTests.execute(self, out, cases), expected)

    def test_fixed_budget_validates_before_allocating_and_recovers(self):
        ir = self.source(BUDGET, 'budget.crk')
        cases = [('malformed', []), ('valid', []), ('malformed', []), ('valid', [])]
        for engine in ('clang', 'direct'):
            with self.subTest(engine=engine):
                out = self.folder / ('budget-' + engine)
                if engine == 'clang':
                    build(ir, out, target='wasm', optimize=True, wasm_memory_pages=3)
                else:
                    build_direct(ir, out, wasm_memory_pages=3)
                self.assertEqual(scalar.DirectWasmTests.execute(self, out, cases), [{'value': '1'}] * 4)

    def test_external_code_cannot_reach_private_bytes(self):
        setup = 'error Error { include text.Error }\nfn main() -> Error!void {\n    mut heap = system_allocator()\n    let s = [1]u8 {65}\n    mut t = try text.from_slice(mut heap, s)\n    '
        for statement in ['print(t.bytes.len)', 't.bytes[0] = 66', 'let v = view(t.bytes)',
                          'try buffer_push(mut t.bytes, 255)', 'for b in t.bytes { print(b) }',
                          'let text.Text {bytes: raw} = move t',
                          'let u = text.Text {bytes: try buffer(u8, mut heap, 1)}',
                          'print(t)', 'mut u = try text.from_slice(mut heap, s) assert(t == u)',
                          'assert(text.from_slice(mut heap, s) == text.from_slice(mut heap, s))']:
            with self.subTest(statement=statement):
                self.rejected(setup + statement + '\n    return\n}\n')

    def test_generic_wrappers_do_not_open_text(self):
        # A generic body cannot name the field of an unconstrained T at all.
        self.rejected('error Error { include text.Error }\ntype Wrap(comptime T: Type) { item: T }\n'
                      'fn peek(comptime T: Type, w: Wrap(T)) -> usize { return w.item.bytes.len }\n'
                      'fn main() -> Error!void { mut heap = system_allocator() let s = [0]u8 {} let n = peek(text.Text, Wrap(text.Text) {item: try text.from_slice(mut heap, s)}) return }\n',
                      ('E107', 'E206'))
        self.rejected('error Error { include text.Error }\ntype Wrap(comptime T: Type) { item: T }\n'
                      'fn main() -> Error!void { mut heap = system_allocator() let s = [0]u8 {} let a = Wrap(text.Text) {item: try text.from_slice(mut heap, s)} let b = Wrap(text.Text) {item: try text.from_slice(mut heap, s)} assert(a == b) return }\n')
        # Moving a whole Text through a generic wrapper stays legal.
        ir = self.source(IMPORT + 'error Error { include text.Error }\ntype Wrap(comptime T: Type) { item: T }\n'
                                  'fn open(comptime T: Type, w: Wrap(T)) -> T { let Wrap(T) {item: v} = move w return move v }\n'
                                  'fn main() -> Error!void { mut heap = system_allocator() let s = [1]u8 {90} mut t = open(text.Text, Wrap(text.Text) {item: try text.from_slice(mut heap, s)}) print(text.len(mut t)) return }\n', 'wrap.crk')
        lines = []
        vm = Interpreter(ir, lines.append)
        vm.run('main')
        self.assertEqual((lines, vm.live), (['1'], 0))

    def test_pass_fixture_exact_output(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', ROOT / 'tests/pass/text.crk'],
                             capture_output=True, timeout=60)
        self.assertEqual((run.returncode, run.stdout.splitlines()[:1]), (0, [b'233']), run.stderr.decode())


if __name__ == '__main__':
    unittest.main()

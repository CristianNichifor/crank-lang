"""Staged core.map (new/len/contains/get/add/set, rehash) and the unstable Text
hash (docs/OPERATIONAL-CONTRACT.md section 14). take/update wait for the
replace/swap_remove primitives."""
import ctypes
import itertools
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from backend import build
from conformance import checked
from direct_wasm import build as build_direct
from frontend import Fault
from runtime import Cell, Interpreter
from test_utf8 import accepted, scalar_vectors
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
MAP = 'import core.map.{Map,new,len,contains,get,add,set}\n'
ERRORS = """fn dup() -> !void { return fail("duplicate key") }
fn invalid() -> !void { return fail("invalid UTF-8") }
fn missing() -> !i32 { return fail("key not found") }
fn too_large() -> !void { return fail("map too large") }
fn oom() -> !void { return fail("allocation failed") }
fn ok() -> !void { return }
"""


def oracle(data):
    h = 7
    for b in data:
        h = (h * 31 + b) % 1000000007
    return h


def congruent_keys(count, modulus=1024):
    """ASCII keys whose oracle hash agrees modulo `modulus`, so they share a
    bucket at every power-of-two size up to it."""
    keys, residue = [], None
    for n in itertools.count():
        key = ('c%05d' % n).encode()
        if residue is None:
            residue = oracle(key) % modulus
        if oracle(key) % modulus == residue:
            keys.append(key)
            if len(keys) == count:
                return keys


def array(data):
    return f'[{len(data)}]u8 {{{", ".join(map(str, data))}}}' if data else '[0]u8 {}'


def ascii_key():
    # Key i as the 4 ASCII bytes "k" + three digits.
    return """fn key(i: u32) -> [4]u8 {
    return [4]u8 {107, (48 + i / 100 % 10) as u8, (48 + i / 10 % 10) as u8, (48 + i % 10) as u8}
}
"""


class MapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)

    def source(self, text, name):
        path = self.folder / name
        path.write_text(text)
        return checked(path)

    def run_main(self, text, name, limit=None):
        lines = []
        ir = self.source(text, name)
        vm = Interpreter(ir, lines.append, **({'limit': limit} if limit else {}))
        vm.run('main')
        return lines, vm.live

    def rejected(self, text, codes):
        with self.assertRaises(Fault, msg=text) as caught:
            self.source(text, 'reject.uni')
        self.assertIn(caught.exception.diagnostic.code, codes, caught.exception.diagnostic.message)

    def guests(self, ir, name, cases, pages=None):
        results = {}
        for engine in ('clang', 'direct'):
            out = self.folder / f'{name}-{engine}'
            extra = {'wasm_memory_pages': pages} if pages else {}
            if engine == 'clang':
                build(ir, out, target='wasm', optimize=True, **extra)
            else:
                build_direct(ir, out, **extra)
            results[engine] = scalar.DirectWasmTests.execute(self, out, cases)
        return results

    def test_unstable_hash_matches_oracle_for_text_and_slices(self):
        vectors = [w for w in scalar_vectors() if len(w) <= 4]
        # Kept simple: the probe returns the slice hash, and 0 when a valid
        # text disagrees with it (the oracle hash is never 0 for these inputs).
        ir = self.source('import core.text.{Text,from_slice,hash_unstable,hash_bytes_unstable}\n' + """
fn text_hash(wire: []u8) -> !u64 {
    mut t = try from_slice(wire)
    return hash_unstable(mut t)
}
export fn probe(word: u32, length: usize) -> u64 {
    let bytes = [6]u8 {
        255, (word & 255) as u8, ((word >> 8) & 255) as u8,
        ((word >> 16) & 255) as u8, (word >> 24) as u8, 255
    }
    let wire = bytes[1..1+length]
    let raw = hash_bytes_unstable(wire)
    let text = text_hash(wire) catch raw
    if text != raw { return 0 }
    if live_allocations() != 0 { return 1 }
    return raw
}
fn main() {}
""", 'hash.uni')
        vm = Interpreter(ir, limit=50000000)
        fn = ir.functions[ir.exports['probe']]
        out = self.folder / 'hash-native'
        _, manifest = build(ir, out, optimize=True, target='native')
        native = getattr(ctypes.CDLL(str(out / 'module.so')), manifest['probe']['symbol'])
        native.argtypes = [ctypes.c_uint32, ctypes.c_uint64]
        native.restype = ctypes.c_uint64
        for wire in vectors:
            word, n = int.from_bytes(wire, 'little'), len(wire)
            want = oracle(wire)
            self.assertNotIn(want, (0, 1))
            got = vm.invoke(fn, {'word': Cell(word), 'length': Cell(n)})
            self.assertEqual((got, native(word, n)), (want, want), (wire, accepted(wire)))
        sample = vectors[::23]
        cases = [('probe', [int.from_bytes(w, 'little'), len(w)]) for w in sample]
        expected = [{'value': str(oracle(w))} for w in sample]
        for engine, got in self.guests(ir, 'hash', cases).items():
            self.assertEqual(got, expected, engine)

    def test_forced_collisions_keep_every_entry_correct(self):
        keys = congruent_keys(240)
        absent = congruent_keys(241)[-1]
        decls = ''.join(f'fn k{i}() -> [{len(k)}]u8 {{ return {array(k)} }}\n' for i, k in enumerate(keys))
        adds = ''.join(f'    let a{i} = k{i}()\n    try add(i32, mut m, a{i}, {i})\n' for i in range(len(keys)))
        checks = ''.join(f'    let g{i} = k{i}()\n    if (try get(i32, mut m, g{i})) != {i} * mult {{ return {1000 + i} }}\n'
                         for i in range(len(keys)))
        sets = ''.join(f'    let s{i} = k{i}()\n    try set(i32, mut m, s{i}, {i} * 3)\n' for i in range(len(keys)))
        program = MAP + ERRORS + decls + f"""
fn verify(m: mut Map(i32), mult: i32) -> !i32 {{
{checks}    return 0
}}
fn run() -> !i32 {{
    mut m = try new(i32, 1)
{adds}    if len(i32, mut m) != {len(keys)} {{ return 1 }}
    let first = try verify(mut m, 1)
    if first != 0 {{ return first }}
    // Duplicates are rejected without touching the map; set overwrites in place.
    let again = k7()
    if add(i32, mut m, again, 99) != dup() {{ return 2 }}
    let before = live_allocations()
{sets}    if live_allocations() != before {{ return 3 }}
    if len(i32, mut m) != {len(keys)} {{ return 4 }}
    let second = try verify(mut m, 3)
    if second != 0 {{ return second }}
    let gone = {array(absent)}
    if contains(i32, mut m, gone) {{ return 5 }}
    if get(i32, mut m, gone) != missing() {{ return 6 }}
    return 0
}}
fn main() -> !void {{
    print(try run())
    print(live_allocations())
    return
}}
"""
        lines, live = self.run_main(program, 'collide.uni', limit=200000000)
        self.assertEqual((lines, live), (['0', '0'], 0))
        run = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', self.folder / 'collide.uni', '--steps', '200000000'],
                             capture_output=True, timeout=300)
        self.assertEqual((run.returncode, run.stdout.splitlines()[:2]), (0, [b'0', b'0']), run.stderr.decode()[-500:])

    def test_validation_duplicates_and_missing_keys(self):
        lines, live = self.run_main(MAP + ERRORS + """
fn run() -> !i32 {
    mut m = try new(Buffer(u8), 0)
    let name = [4]u8 {110, 97, 109, 101}
    let bad = [2]u8 {195, 40}
    let base = live_allocations()
    // Invalid keys fail validation first; the consumed value is dropped once.
    if add(Buffer(u8), mut m, bad, try buffer(u8, 3)) != invalid() { return 1 }
    if live_allocations() != base { return 2 }
    try add(Buffer(u8), mut m, name, try buffer(u8, 2))
    let after = live_allocations()
    if add(Buffer(u8), mut m, name, try buffer(u8, 5)) != dup() { return 3 }
    if live_allocations() != after { return 4 }
    // Lookups never validate: an invalid slice simply matches nothing.
    if contains(Buffer(u8), mut m, bad) { return 5 }
    if !contains(Buffer(u8), mut m, name) { return 6 }
    let empty = [0]u8 {}
    if contains(Buffer(u8), mut m, empty) { return 7 }
    try add(Buffer(u8), mut m, empty, try buffer(u8, 0))
    if !contains(Buffer(u8), mut m, empty) or len(Buffer(u8), mut m) != 2 { return 8 }
    mut c = try new(i32, 0)
    if set(i32, mut c, bad, 1) != invalid() { return 9 }
    if get(i32, mut c, name) != missing() { return 10 }
    try set(i32, mut c, name, 4)
    try set(i32, mut c, name, 5)
    if (try get(i32, mut c, name)) != 5 or len(i32, mut c) != 1 { return 11 }
    return 0
}
fn main() -> !void {
    print(try run())
    print(live_allocations())
    return
}
""", 'semantics.uni')
        self.assertEqual((lines, live), (['0', '0'], 0))

    def test_capacity_limits(self):
        lines, live = self.run_main(MAP + ERRORS + """
fn status(r: !Map(i32)) -> !void {
    let m = try move r
    return
}
fn main() {
    print(status(new(i32, 1048577)) == too_large())
    print(status(new(i32, 18446744073709551615)) == too_large())
    print(status(new(i32, 0)) == ok())
    print(status(new(i32, 3)) == ok())
    print(live_allocations())
}
""", 'limits.uni')
        self.assertEqual((lines, live), (['true', 'true', 'true', 'true', '0'], 0))
        # The maximum bucket count is accepted on native (24 MiB of descriptors).
        ir = self.source(MAP + """
fn run() -> !i32 {
    mut m = try new(i32, 1048576)
    let k = [1]u8 {65}
    try set(i32, mut m, k, 1)
    return len(i32, mut m) as i32
}
export fn probe() -> i32 { return run() catch -1 }
fn main() {}
""", 'max.uni')
        out = self.folder / 'max-native'
        _, manifest = build(ir, out, optimize=True, target='native')
        native = getattr(ctypes.CDLL(str(out / 'module.so')), manifest['probe']['symbol'])
        native.restype = ctypes.c_int32
        self.assertEqual(native(), 1)

    def test_out_of_memory_preserves_logical_contents_and_recovers(self):
        # Fill a three-page instance with 1 KiB blocks, then insert until an add
        # reports allocation failure; every acknowledged key must stay readable.
        # Releasing the filler frees only 1 KiB blocks: both Wasm allocators reuse
        # blocks first-fit without splitting or coalescing, so rehash preparation
        # (larger outer buffers) keeps failing. Inserting must still continue
        # (failed rehash is non-fatal) until a genuine allocation failure, with
        # every key readable and nothing leaked. Later calls on the same instance
        # are fragmented further; they must stay consistent and leak-free.
        ir = self.source(MAP + ERRORS + ascii_key() + """
type Hog { bytes: Buffer(u8) }
fn grab(hogs: mut Buffer(Hog)) -> !void {
    let chunk = try buffer(u8, 1024)
    try buffer_push(mut hogs, Hog {bytes: move chunk})
    return
}
fn check(m: mut Map(i32), upto: u32) -> bool {
    mut i: u32 = 0
    while i < upto {
        let k = key(i)
        let v = get(i32, mut m, k) catch -1
        if v != i as i32 { return false }
        i += 1
    }
    let next = key(upto)
    return !contains(i32, mut m, next) and len(i32, mut m) == upto as usize
}
// Adds keys from `from` until an allocation failure; any other error is a fault.
fn fill(m: mut Map(i32), from: u32) -> u32 {
    mut n = from
    while n < 999 {
        let k = key(n)
        let r = add(i32, mut m, k, n as i32)
        if r != ok() {
            if r != oom() { return 5000 }
            return n
        }
        n += 1
    }
    return n
}
fn run() -> !i32 {
    mut m = try new(i32, 1)
    mut hogs = try buffer_reserve(Hog, 256)
    while hogs.len < 256 {
        if grab(mut hogs) != ok() { break }
    }
    if hogs.len == 256 { return -1 }
    let first = fill(mut m, 0)
    if first >= 999 { return -2 }
    if !check(mut m, first) { return -3 }
    let released = move hogs
    let second = fill(mut m, first)
    if second >= 999 { return -4 }
    if !check(mut m, second) { return -5 }
    return (second - first) as i32
}
export fn probe() -> i32 {
    let v = run() catch -100
    if live_allocations() != 0 { return -200 }
    return v
}
fn main() {}
""", 'oom.uni')
        for engine, got in self.guests(ir, 'oom', [('probe', [])] * 3, pages=3).items():
            values = [int(r['value']) for r in got]
            self.assertGreaterEqual(values[0], 20, (engine, values))
            self.assertTrue(all(v >= 0 for v in values), (engine, values))

    def test_pop_never_shrinks_capacity(self):
        # The rehash move-phase proof relies on this on every engine.
        ir = self.source("""type Row { cells: Buffer(u8), n: i32 }
fn run() -> !i32 {
    mut owned = try buffer_reserve(Row, 5)
    mut plain = try buffer_reserve(i64, 7)
    mut i = 0
    while i < 5 {
        try buffer_push(mut owned, Row {cells: try buffer(u8, 1), n: i})
        try buffer_push(mut plain, i as i64)
        i += 1
    }
    while owned.len > 0 {
        let r = try buffer_pop(mut owned)
        let v = try buffer_pop(mut plain)
        if buffer_capacity(owned) != 5 or buffer_capacity(plain) != 7 { return -1 }
    }
    try buffer_push(mut owned, Row {cells: try buffer(u8, 1), n: 9})
    if buffer_capacity(owned) != 5 { return -2 }
    return (buffer_capacity(owned) + buffer_capacity(plain)) as i32
}
export fn probe() -> i32 { return run() catch -100 }
fn main() -> !void {
    print(try run())
    return
}
""", 'pop.uni')
        lines = []
        Interpreter(ir, lines.append).run('main')
        self.assertEqual(lines, ['12'])
        for engine, got in self.guests(ir, 'pop', [('probe', [])]).items():
            self.assertEqual(got, [{'value': '12'}], engine)

    def test_value_admission(self):
        self.rejected(MAP + 'fn f(m: mut Map(Buffer(u8)), k: []u8) -> !void { try set(Buffer(u8), mut m, k, try buffer(u8, 1)) return }\nfn main() {}\n',
                      ('E122', 'E160'))
        self.rejected(MAP + 'fn f(m: mut Map(Buffer(u8)), k: []u8) -> !void { let v = try get(Buffer(u8), mut m, k) return }\nfn main() {}\n',
                      ('E122', 'E160'))
        lines, live = self.run_main(MAP + """type Pair { a: i32, b: u8 }
fn main() -> !void {
    mut m = try new(Pair, 2)
    mut nested = try new(Map(i32), 1)
    let k = [1]u8 {75}
    try set(Pair, mut m, k, Pair {a: 3, b: 4})
    try add(Map(i32), mut nested, k, try new(i32, 1))
    let p = try get(Pair, mut m, k)
    print(p.a + p.b as i32 + len(Map(i32), mut nested) as i32)
    return
}
""", 'admission.uni')
        self.assertEqual((lines, live), (['8'], 0))

    def test_internals_stay_private(self):
        prefix = MAP + 'fn main() -> !void { mut m = try new(i32, 1) mut n = try new(i32, 1) '
        for statement in ['print(m.count)', 'print(m.buckets.len)', 'm.active = 0', 'print(m)', 'assert(m == n)',
                          'let Map(i32) {buckets: b, active: a, count: c} = move m',
                          'assert(new(i32, 1) == new(i32, 1))']:
            with self.subTest(statement=statement):
                self.rejected(prefix + statement + ' return }\n', ('E206',))
        for name in ('Entry', 'Bucket', 'rehash'):
            with self.subTest(name=name):
                self.rejected(f'import core.map.{{{name}}}\nfn main() {{}}\n', ('E204',))

    def test_pass_fixture_exact_output(self):
        run = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', ROOT / 'tests/pass/map.uni'],
                             capture_output=True, timeout=120)
        self.assertEqual((run.returncode, run.stdout), (0, b'24\n2\n0\n'), run.stderr.decode())


if __name__ == '__main__':
    unittest.main()

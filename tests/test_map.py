"""Staged core.map (new/len/contains/get/add/set, rehash) and the unstable Text
hash (docs/reference/operational-contract.md section 14). take/update wait for the
replace/swap_remove primitives."""
import itertools
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from native_exports import native_calls
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Cell, Interpreter, Result
from test_utf8 import accepted, scalar_vectors
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
MAP = 'import "core:map"\n'
ERRORS = """
fn dup() -> map.Error!void { fail map.Error.DuplicateKey }
fn invalid() -> map.Error!void { fail map.Error.InvalidUtf8 }
fn absent(m: ref map.Map(i32), k: []u8) -> bool {
    let found: i32 = map.get(i32, m, k) catch |e| { return e == map.Error.KeyNotFound }
    return false
}
fn too_large() -> map.Error!void { fail map.Error.MapTooLarge }
fn oom() -> map.Error!void { fail map.Error.OutOfMemory }
fn ok() -> map.Error!void { return }
"""


def oracle(data):
    """Independent copy of core.text.hash_bytes_unstable (seeded multiply-mix)."""
    mask, k, h = 2**64 - 1, 11400714819323198485, 2611923443488327891
    n = len(data)
    h ^= n
    if n >= 8:
        words = [data[i:i + 8] for i in range(0, n - 8, 8)] + [data[n - 8:], bytes(8)]
    elif n >= 4:
        words = [data[:4] + data[n - 4:], bytes(8)]
    else:
        words = [bytes([data[n - 1], data[n // 2], data[0]]) if n else b'', bytes(8)]
    for word in words:
        h = ((h ^ int.from_bytes(word, 'little')) * k) & mask
        h ^= h >> 32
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


# Malformed keys on every slice-key insert path. Both tables sit at their growth
# threshold, so a key that got past validation would rehash before its copy.
INVALID_KEYS = """import "core:map"
import "core:set" as core_set
import "core:text" as texts
import "base:mem"

error Error { include mem.ArenaError, include map.Error, include texts.Error }

fn invalid() -> map.Error!void { fail map.Error.InvalidUtf8 }
fn invalid_b() -> map.Error!bool { fail map.Error.InvalidUtf8 }
fn invalid_text() -> texts.Error!void { fail texts.Error.InvalidUtf8 }
fn dup() -> map.Error!void { fail map.Error.DuplicateKey }
fn status(r: texts.Error!texts.Text) -> texts.Error!void {
    let t = try move r
    return
}
// Malformed keys: bad continuation, stray byte, surrogate, truncated, overlong.
fn bad(i: u32) -> [4]u8 {
    if i == 0 { return [4]u8 {195, 40, 0, 0} }
    if i == 1 { return [4]u8 {255, 0, 0, 0} }
    if i == 2 { return [4]u8 {237, 160, 128, 0} }
    if i == 3 { return [4]u8 {226, 130, 0, 0} }
    return [4]u8 {97, 192, 175, 0}
}
fn bad_len(i: u32) -> usize {
    if i == 1 { return 1 }
    if i == 2 or i == 4 { return 3 }
    return 2
}
fn on_the_heap() -> map.Error!i32 {
    mut heap = system_allocator()
    mut m = try map.new(i32, mut heap, 1)
    try map.add(i32, mut m, view([1]u8 {97}), 1)
    try map.add(i32, mut m, view([1]u8 {98}), 2)
    mut s = try core_set.new(mut heap, 1)
    if !(try core_set.insert(mut s, view([1]u8 {97}))) { return 1 }
    if !(try core_set.insert(mut s, view([1]u8 {98}))) { return 2 }
    let base = live_allocations()
    mut i: u32 = 0
    while i < 5 {
        let raw = bad(i)
        let k = raw[0..bad_len(i)]
        if map.add(i32, mut m, k, 3) != invalid() { return 3 }
        if map.set(i32, mut m, k, 3) != invalid() { return 4 }
        if core_set.insert(mut s, k) != invalid_b() { return 5 }
        if live_allocations() != base { return 6 }
        if map.contains(i32, m, k) { return 7 }
        i += 1
    }
    if map.len(i32, m) != 2 or core_set.len(s) != 2 { return 8 }
    if map.add(i32, mut m, view([1]u8 {97}), 9) != dup() { return 9 }
    if live_allocations() != base { return 10 }
    try map.add(i32, mut m, view([2]u8 {195, 169}), 3)
    try map.set(i32, mut m, view([3]u8 {226, 130, 172}), 4)
    if !(try core_set.insert(mut s, view([2]u8 {195, 169}))) { return 11 }
    if map.len(i32, m) != 4 or core_set.len(s) != 3 { return 12 }
    if !map.contains(i32, m, view([3]u8 {226, 130, 172})) { return 13 }
    return 0
}
fn in_arena() -> Error!i32 {
    mut heap = system_allocator()
    mut slabs = try arena(mut heap, 4096)
    mut keys = try arena(mut heap, 1024)
    mut m = try map.new(i32, mut slabs, 1)
    try map.add(i32, mut m, view([1]u8 {97}), 1)
    try map.add(i32, mut m, view([1]u8 {98}), 2)
    mut s = try core_set.new(mut slabs, 1)
    if !(try core_set.insert(mut s, view([1]u8 {97}))) { return 21 }
    if !(try core_set.insert(mut s, view([1]u8 {98}))) { return 22 }
    let slab_room = arena_remaining(mut slabs)
    let key_room = arena_remaining(mut keys)
    let base = live_allocations()
    mut i: u32 = 0
    while i < 5 {
        let raw = bad(i)
        let k = raw[0..bad_len(i)]
        if map.add(i32, mut m, k, 3) != invalid() { return 23 }
        if map.set(i32, mut m, k, 3) != invalid() { return 24 }
        if core_set.insert(mut s, k) != invalid_b() { return 25 }
        if status(texts.from_slice(mut keys, k)) != invalid_text() { return 26 }
        if arena_remaining(mut keys) != key_room or arena_remaining(mut slabs) != slab_room { return 27 }
        if live_allocations() != base { return 28 }
        i += 1
    }
    if map.len(i32, m) != 2 or core_set.len(s) != 2 { return 29 }
    if map.add(i32, mut m, view([1]u8 {97}), 9) != dup() { return 30 }
    if arena_remaining(mut keys) != key_room { return 31 }
    try map.add(i32, mut m, view([2]u8 {195, 169}), 3)
    try map.set(i32, mut m, view([3]u8 {226, 130, 172}), 4)
    if !(try core_set.insert(mut s, view([2]u8 {195, 169}))) { return 32 }
    let t = try texts.from_slice(mut keys, view([3]u8 {226, 130, 172}))
    let bytes = texts.into_bytes(move t)
    if bytes.len != 3 or bytes[2] != 172 { return 33 }
    if map.len(i32, m) != 4 or core_set.len(s) != 3 { return 34 }
    return 0
}
export extern "C" fn probe() -> i32 {
    let a = on_the_heap() catch -1
    if a != 0 { return a }
    let b = in_arena() catch -2
    if live_allocations() != 0 { return -3 }
    return b
}
fn main() { print(probe()) }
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
            self.source(text, 'reject.crk')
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
        ir = self.source('import "core:text" as core_text\n' + """
fn text_hash(wire: []u8) -> core_text.Error!u64 {
    mut heap = system_allocator()
    mut t = try core_text.from_slice(mut heap, wire)
    return core_text.hash_unstable(t)
}
export extern "C" fn probe(word: u32, length: usize) -> u64 {
    let bytes = [6]u8 {
        255, (word & 255) as u8, ((word >> 8) & 255) as u8,
        ((word >> 16) & 255) as u8, (word >> 24) as u8, 255
    }
    let wire = bytes[1..1+length]
    let raw = core_text.hash_bytes_unstable(wire)
    let text = text_hash(wire) catch raw
    if text != raw { return 0 }
    if live_allocations() != 0 { return 1 }
    return raw
}
fn main() {}
""", 'hash.crk')
        vm = Interpreter(ir, limit=50000000)
        fn = ir.functions[ir.exports['probe']]
        out = self.folder / 'hash-native'
        build(ir, out, optimize=True, target='native')
        calls = [('probe', [int.from_bytes(w, 'little'), len(w)]) for w in vectors]
        for wire, native in zip(vectors, native_calls(out, calls), strict=True):
            word, n = int.from_bytes(wire, 'little'), len(wire)
            want = oracle(wire)
            self.assertNotIn(want, (0, 1))
            got = vm.invoke(fn, {'word': Cell(word), 'length': Cell(n)})
            self.assertEqual((got, native), (want, want), (wire, accepted(wire)))
        sample = vectors[::23]
        cases = [('probe', [int.from_bytes(w, 'little'), len(w)]) for w in sample]
        expected = [{'value': str(oracle(w))} for w in sample]
        for engine, got in self.guests(ir, 'hash', cases).items():
            self.assertEqual(got, expected, engine)

    def test_unstable_hash_matches_oracle_across_word_boundaries(self):
        data = bytes((i * 197 + 31) % 256 for i in range(40))
        lengths = (0, 1, 2, 3, 4, 5, 7, 8, 9, 15, 16, 17, 23, 24, 25, 31, 32, 33)
        offsets = (0, 1, 5)
        ir = self.source(f'''import "core:text" as core_text
export extern "C" fn probe(start: usize, length: usize) -> u64 {{
    let data = {array(data)}
    return core_text.hash_bytes_unstable(data[start..start + length])
}}
fn main() {{}}
''', 'hash-boundaries.crk')
        calls = [('probe', [start, length]) for start in offsets for length in lengths]
        expected = [oracle(data[start:start + length]) for _, (start, length) in calls]
        vm = Interpreter(ir)
        fn = ir.functions[ir.exports['probe']]
        interpreted = [vm.invoke(fn, {'start': Cell(start), 'length': Cell(length)})
                       for _, (start, length) in calls]
        out = self.folder / 'hash-boundaries-native'
        build(ir, out, optimize=True, target='native')
        self.assertEqual(interpreted, expected)
        self.assertEqual(native_calls(out, calls), expected)
        expected_wasm = [{'value': str(value)} for value in expected]
        for engine, got in self.guests(ir, 'hash-boundaries', calls).items():
            self.assertEqual(got, expected_wasm, engine)

    def test_forced_collisions_keep_every_entry_correct(self):
        keys = congruent_keys(240)
        absent = congruent_keys(241)[-1]
        decls = ''.join(f'fn k{i}() -> [{len(k)}]u8 {{ return {array(k)} }}\n' for i, k in enumerate(keys))
        adds = ''.join(f'    let a{i} = k{i}()\n    try map.add(i32, mut m, a{i}, {i})\n' for i in range(len(keys)))
        checks = ''.join(f'    let g{i} = k{i}()\n    if (try map.get(i32, m, g{i})) != {i} * mult {{ return {1000 + i} }}\n'
                         for i in range(len(keys)))
        sets = ''.join(f'    let s{i} = k{i}()\n    try map.set(i32, mut m, s{i}, {i} * 3)\n' for i in range(len(keys)))
        program = MAP + ERRORS + decls + f"""
fn verify(m: mut map.Map(i32), mult: i32) -> map.Error!i32 {{
{checks}    return 0
}}
fn run() -> map.Error!i32 {{
    mut heap = system_allocator()
    mut m = try map.new(i32, mut heap, 1)
{adds}    if map.len(i32, m) != {len(keys)} {{ return 1 }}
    let first = try verify(mut m, 1)
    if first != 0 {{ return first }}
    // Duplicates are rejected without touching the map; set overwrites in place.
    let again = k7()
    if map.add(i32, mut m, again, 99) != dup() {{ return 2 }}
    let before = live_allocations()
{sets}    if live_allocations() != before {{ return 3 }}
    if map.len(i32, m) != {len(keys)} {{ return 4 }}
    let second = try verify(mut m, 3)
    if second != 0 {{ return second }}
    let gone = {array(absent)}
    if map.contains(i32, m, gone) {{ return 5 }}
    if !absent(m, gone) {{ return 6 }}
    return 0
}}
fn main() -> map.Error!void {{
    print(try run())
    print(live_allocations())
    return
}}
"""
        lines, live = self.run_main(program, 'collide.crk', limit=200000000)
        self.assertEqual((lines, live), (['0', '0'], 0))
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', self.folder / 'collide.crk', '--steps', '200000000'],
                             capture_output=True, timeout=300)
        self.assertEqual((run.returncode, run.stdout.splitlines()[:2]), (0, [b'0', b'0']), run.stderr.decode()[-500:])

    def test_ordered_take_matches_insertion_order_under_collision_churn(self):
        # All six-byte keys begin in the same slot through every growth.
        # Removing and reinserting fills the byte slab repeatedly.
        keys = congruent_keys(12, 64)
        order = {}
        probes, expected = [], []
        for step in range(160):
            i = (step * 7 + step // 13) % len(keys)
            probes.append(i)
            if i in order:
                del order[i]
            else:
                order[i] = None
            expected.extend(order)
        lines, live = self.run_main(MAP + f"""
fn main() -> map.Error!void {{
    mut heap = system_allocator()
    mut m = try map.new(u8, mut heap, 0)
    let keys = {array(b''.join(keys))}
    let probes = {array(probes)}
    let expected = {array(expected)}
    mut cursor: usize = 0
    for id in probes {{
        let start = id as usize * 6
        let key = keys[start..start + 6]
        if map.contains(m, key) {{
            assert_equal(try map.take_ordered(mut m, key), id)
        }} else {{
            try map.add(mut m, key, id)
        }}
        for entry in m {{
            assert_equal(entry.value, expected[cursor])
            let at = entry.value as usize * 6
            assert_equal(try map.get(m, keys[at..at + 6]), entry.value)
            cursor += 1
        }}
    }}
    assert_equal(cursor, expected.len)
}}
""", 'ordered.crk', limit=20000000)
        self.assertEqual((lines, live), ([], 0))

    def test_validation_duplicates_and_missing_keys(self):
        lines, live = self.run_main(MAP + ERRORS + """
fn run() -> map.Error!i32 {
    mut heap = system_allocator()
    mut m = try map.new(Buffer(u8), mut heap, 0)
    let name = [4]u8 {110, 97, 109, 101}
    let bad = [2]u8 {195, 40}
    let base = live_allocations()
    // Invalid keys fail validation first; the consumed value is dropped once.
    if map.add(Buffer(u8), mut m, bad, try buffer(u8, mut heap, 3)) != invalid() { return 1 }
    if live_allocations() != base { return 2 }
    try map.add(Buffer(u8), mut m, name, try buffer(u8, mut heap, 2))
    let after = live_allocations()
    if map.add(Buffer(u8), mut m, name, try buffer(u8, mut heap, 5)) != dup() { return 3 }
    if live_allocations() != after { return 4 }
    // Lookups never validate: an invalid slice simply matches nothing.
    if map.contains(Buffer(u8), m, bad) { return 5 }
    if !map.contains(Buffer(u8), m, name) { return 6 }
    let empty = [0]u8 {}
    if map.contains(Buffer(u8), m, empty) { return 7 }
    try map.add(Buffer(u8), mut m, empty, try buffer(u8, mut heap, 0))
    if !map.contains(Buffer(u8), m, empty) or map.len(Buffer(u8), m) != 2 { return 8 }
    mut c = try map.new(i32, mut heap, 0)
    if map.set(i32, mut c, bad, 1) != invalid() { return 9 }
    if !absent(c, name) { return 10 }
    try map.set(i32, mut c, name, 4)
    try map.set(i32, mut c, name, 5)
    if (try map.get(i32, c, name)) != 5 or map.len(i32, c) != 1 { return 11 }
    return 0
}
fn main() -> map.Error!void {
    print(try run())
    print(live_allocations())
    return
}
""", 'semantics.crk')
        self.assertEqual((lines, live), (['0', '0'], 0))

    def test_capacity_limits(self):
        lines, live = self.run_main(MAP + ERRORS + """
fn status(r: map.Error!map.Map(i32)) -> map.Error!void {
    let m = try move r
    return
}
fn main() {
    mut heap = system_allocator()
    print(status(map.new(i32, mut heap, 1048577)) == too_large())
    print(status(map.new(i32, mut heap, 18446744073709551615)) == too_large())
    print(status(map.new(i32, mut heap, 0)) == ok())
    print(status(map.new(i32, mut heap, 3)) == ok())
    print(live_allocations())
}
""", 'limits.crk')
        self.assertEqual((lines, live), (['true', 'true', 'true', 'true', '0'], 0))
        # The maximum bucket count is accepted on native (a 16 MiB index).
        ir = self.source(MAP + """
fn run() -> map.Error!i32 {
    mut heap = system_allocator()
    mut m = try map.new(i32, mut heap, 1048576)
    let k = [1]u8 {65}
    try map.set(i32, mut m, k, 1)
    return map.len(i32, m) as i32
}
export extern "C" fn probe() -> i32 { return run() catch -1 }
fn main() {}
""", 'max.crk')
        out = self.folder / 'max-native'
        build(ir, out, optimize=True, target='native')
        native = native_calls(out, [('probe', [])])[0]
        self.assertEqual(native, 1)

    def test_out_of_memory_preserves_logical_contents_and_recovers(self):
        # Fill a three-page instance with 1 KiB blocks, then insert until an add
        # reports allocation failure; every acknowledged key must stay readable.
        # Releasing the filler frees only 1 KiB blocks: both Wasm allocators reuse
        # blocks whole, without splitting or coalescing, so rehash preparation
        # (larger outer buffers) keeps failing. Inserting must still continue
        # (failed rehash is non-fatal) until a genuine allocation failure, with
        # every key readable and nothing leaked. Later calls on the same instance
        # are fragmented further; they must stay consistent and leak-free.
        ir = self.source(MAP + ERRORS + ascii_key() + """
type Hog { bytes: Buffer(u8) }
fn grab(hogs: mut Buffer(Hog)) -> map.Error!void {
    mut heap = system_allocator()
    let chunk = try buffer(u8, mut heap, 1024)
    try buffer.push(mut hogs, Hog {bytes: move chunk})
    return
}
fn check(m: mut map.Map(i32), upto: u32) -> bool {
    mut i: u32 = 0
    while i < upto {
        let k = key(i)
        let v: i32 = map.get(i32, m, k) catch { return false }
        if v != i as i32 { return false }
        i += 1
    }
    let next = key(upto)
    return !map.contains(i32, m, next) and map.len(i32, m) == upto as usize
}
// Adds keys from `from` until an allocation failure; any other error is a fault.
fn fill(m: mut map.Map(i32), from: u32) -> u32 {
    mut n = from
    while n < 999 {
        let k = key(n)
        let r = map.add(i32, mut m, k, n as i32)
        if r != ok() {
            if r != oom() { return 5000 }
            return n
        }
        n += 1
    }
    return n
}
fn run() -> map.Error!i32 {
    mut heap = system_allocator()
    mut hogs = try buffer.reserve(Hog, mut heap, 256)
    mut m = try map.new(i32, mut heap, 1)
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
export extern "C" fn probe() -> i32 {
    let v = run() catch -100
    if live_allocations() != 0 { return -200 }
    return v
}
fn main() {}
""", 'oom.crk')
        for engine, got in self.guests(ir, 'oom', [('probe', [])] * 3, pages=3).items():
            values = [int(r['value']) for r in got]
            self.assertGreaterEqual(values[0], 20, (engine, values))
            self.assertTrue(all(v >= 0 for v in values), (engine, values))

    def refusing(self, source, expected, names, turns):
        """Runs probe once for each turn, refusing that turn's call of the named builtins."""
        if isinstance(source, Path):
            ir = checked(source)
        else:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'refused.crk'
                path.write_text(source)
                ir = checked(path)
        for turn in range(1, turns + 1):
            vm = Interpreter(ir)
            real_call, seen = vm.call, 0

            def refuse(node):
                nonlocal seen
                if vm.checker.call_parts(node)[0] in names:
                    seen += 1
                    if seen == turn:
                        return Result(error='allocation failed')
                return real_call(node)

            vm.call = refuse
            with self.subTest(turn=turn):
                self.assertEqual(vm.run('probe'), expected)
                self.assertGreaterEqual(seen, turn)
                self.assertEqual(vm.live, 0)

    def test_refused_entry_takes_its_key_bytes_back(self):
        self.refusing(MAP + '''
            fn added(m: mut map.Map(i32), key: []u8, value: i32) -> bool {
                map.add(mut m, key, value) catch { return false }
                return true
            }
            fn work() -> map.Error!i32 {
                mut heap = system_allocator()
                mut m = try map.new(i32, mut heap, 1)
                mut i: u8 = 0
                while i < 6 {
                    let key = [3]u8 { 107, 48 + i, 33 }
                    let before = map.len(m)
                    if !added(mut m, key, i as i32) {
                        assert_equal(map.len(m), before)
                        assert(!map.contains(m, key))
                        try map.add(mut m, key, i as i32)
                    }
                    assert_equal(map.len(m), before + 1)
                    i += 1
                }
                i = 0
                while i < 6 {
                    assert_equal(try map.get(m, [3]u8 { 107, 48 + i, 33 }), i as i32)
                    i += 1
                }
                return map.len(m) as i32
            }
            export extern "C" fn probe() -> i32 { return work() catch -1 }
            fn main() {}
        ''', 6, {'buffer.push'}, 6)

    def test_graph_model_refused_push_keeps_index_and_arrays_equal(self):
        # The probe sits beside a link to applications/, which its import is relative to.
        # Two edge buckets, three pushes per node and three per directed edge.
        self.refusing(ROOT / 'tests/fixtures/graph-model-refused/probe.crk', 43, {'buffer.push'}, 2 + 4 * 3 + 3 * 3)

    @unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
    def test_native_refused_inserts_leave_every_table_unchanged(self):
        # The interpreter tests refuse one chosen call; here arenas of 64 to 4088
        # bytes refuse wherever they run out, in the compiled undo paths.
        out = self.folder / 'refused-native'
        subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(ROOT / 'tests/fixtures/refused-inserts.crk'),
                        '--target', 'native', '--release', '--native-artifact', 'exe', '-o', str(out)],
                       check=True, capture_output=True, timeout=180)
        run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        words = run.stdout.split()
        self.assertEqual(words[0], b'refused')
        # Interner, map, key_map and pool: nearly every arena is too small for 90 inserts.
        self.assertEqual(len(words), 5)
        for count in words[1:]: self.assertGreater(int(count), 400)

    def test_pop_never_shrinks_capacity(self):
        # The rehash move-phase proof relies on this on every engine.
        ir = self.source("""import "base:mem"
error Error { include mem.Error, include mem.PopError }
type Row { cells: Buffer(u8), n: i32 }
fn run() -> Error!i32 {
    mut heap = system_allocator()
    mut owned = try buffer.reserve(Row, mut heap, 5)
    mut plain = try buffer.reserve(i64, mut heap, 7)
    mut i = 0
    while i < 5 {
        try buffer.push(mut owned, Row {cells: try buffer(u8, mut heap, 1), n: i})
        try buffer.push(mut plain, i as i64)
        i += 1
    }
    while owned.len > 0 {
        let r = try buffer.pop(mut owned)
        let v = try buffer.pop(mut plain)
        if buffer.capacity(owned) != 5 or buffer.capacity(plain) != 7 { return -1 }
    }
    try buffer.push(mut owned, Row {cells: try buffer(u8, mut heap, 1), n: 9})
    if buffer.capacity(owned) != 5 { return -2 }
    return (buffer.capacity(owned) + buffer.capacity(plain)) as i32
}
export extern "C" fn probe() -> i32 { return run() catch -100 }
fn main() -> Error!void {
    print(try run())
    return
}
""", 'pop.crk')
        lines = []
        Interpreter(ir, lines.append).run('main')
        self.assertEqual(lines, ['12'])
        for engine, got in self.guests(ir, 'pop', [('probe', [])]).items():
            self.assertEqual(got, [{'value': '12'}], engine)

    def test_new_reserves_entries_for_the_requested_keys(self):
        # Four keys share the eight-slot index of none, so the difference in
        # arena use is the four entries map.new reserves up front.
        ir = self.source(MAP + """import "base:mem"
error Error { include map.Error, include mem.ArenaError }
fn used(keys: usize) -> Error!usize {
    mut raw = [512]u8 { repeat 0 } mut a = try arena_from_slice(mut raw)
    let before = arena_remaining(mut a)
    let m = try map.new(i32, mut a, keys)
    return before - arena_remaining(mut a)
}
fn run() -> Error!i32 { return (try used(4) - try used(0)) as i32 }
export extern "C" fn probe() -> i32 { return run() catch -1 }
fn main() -> Error!void {
    print(try run())
    return
}
""", 'reserve.crk')
        lines = []
        Interpreter(ir, lines.append).run('main')
        out = self.folder / 'reserve-native'
        build(ir, out, optimize=True, target='native')
        native = native_calls(out, [('probe', [])])[0]
        results = {'interpreter': lines, 'native': [str(native)]}
        results.update({engine: [got[0]['value']] for engine, got in self.guests(ir, 'reserve', [('probe', [])]).items()})
        self.assertEqual(results, dict.fromkeys(results, ['64']))

    def test_value_admission(self):
        self.rejected(MAP + 'fn f(m: mut map.Map(Buffer(u8)), k: []u8) -> map.Error!void { let v: Buffer(u8) = try map.get(Buffer(u8), m, k) return }\nfn main() {}\n',
                      ('E103', 'E122', 'E160'))
        lines, live = self.run_main(MAP + """type Pair { a: i32, b: u8 }
fn main() -> map.Error!void {
    mut heap = system_allocator()
    mut m = try map.new(Pair, mut heap, 2)
    mut nested = try map.new(map.Map(i32), mut heap, 1)
    let k = [1]u8 {75}
    try map.set(Pair, mut m, k, Pair {a: 3, b: 4})
    try map.add(map.Map(i32), mut nested, k, try map.new(i32, mut heap, 1))
    let p = try map.get(Pair, m, k)
    try map.set(map.Map(i32), mut nested, k, try map.new(i32, mut heap, 4))
    print(p.a + p.b as i32 + map.len(map.Map(i32), nested) as i32)
    return
}
""", 'admission.crk')
        self.assertEqual((lines, live), (['8'], 0))

    def test_internals_stay_private(self):
        prefix = MAP + 'fn main() -> map.Error!void { mut heap = system_allocator() mut m = try map.new(i32, mut heap, 1) mut n = try map.new(i32, mut heap, 1) '
        for statement in ['print(m.entries.len)', 'print(m.slots.len)', 'm.dead = 0', 'print(m)', 'assert(m == n)',
                          'let map.Map(i32) {entries: e, keys: k, dead: d, slots: s} = move m',
                          'assert(map.new(i32, mut heap, 1) == map.new(i32, mut heap, 1))']:
            with self.subTest(statement=statement):
                self.rejected(prefix + statement + ' return }\n', ('E206',))
        for name in ('Entry', 'probe', 'compact'):
            with self.subTest(name=name):
                self.rejected(MAP + f'fn main() {{ let private = map.{name}(1) }}\n', ('E204',))

    def test_invalid_slice_keys_fail_before_any_allocation(self):
        # Every slice-key insert path, at a growth threshold, on all backends.
        ir = self.source(INVALID_KEYS, 'invalid-keys.crk')
        lines, live = self.run_main(INVALID_KEYS, 'invalid-keys-run.crk')
        self.assertEqual((lines, live), (['0'], 0))
        out = self.folder / 'invalid-keys-native'
        build(ir, out, optimize=True, target='native')
        native = native_calls(out, [('probe', [])])[0]
        self.assertEqual(native, 0)
        for engine, got in self.guests(ir, 'invalid-keys', [('probe', [])] * 2).items():
            self.assertEqual(got, [{'value': '0'}] * 2, engine)

    def test_slice_key_inserts_validate_once(self):
        from tools.bench.config_arena_counters import counting_interpreter
        cases = {
            'add': ('map', 'mut m = try map.new(i32, mut heap, 1)', 'try map.add(i32, mut m, k, 1)'),
            'set': ('map', 'mut m = try map.new(i32, mut heap, 1)', 'try map.set(i32, mut m, k, 1)'),
            'insert': ('set', 'mut s = try set.new(mut heap, 1)', 'let added = try set.insert(mut s, k)'),
            'from_slice': ('text', 'mut a = try arena(mut heap, 8192)',
                           'let t = try text.from_slice(mut a, view(k))'),
        }
        for name, (module, setup, insert) in cases.items():
            with self.subTest(api=name):
                header = {'set': 'import "core:map"\nerror Error { include map.Error }\n',
                          'map': 'error Error { include map.Error }\n',
                          'text': 'import "base:mem"\n'
                                        'error Error { include mem.ArenaError, include text.Error }\n'}[module]
                ir = self.source(f'import "core:{module}"\n' + header + ascii_key() + f"""
fn main() -> Error!void {{
    mut heap = system_allocator()
    {setup}
    mut i: u32 = 0
    while i < 9 {{
        let k = key(i)
        {insert}
        i += 1
    }}
    return
}}
""", f'once-{name}.crk')
                vm = counting_interpreter(Interpreter, ROOT)(ir, lambda line: None)
                vm.run('main')
                self.assertEqual(vm.live, 0)
                self.assertEqual(vm.calls['core.utf8.validate'], 9)

    def test_get_or_add_counts_in_one_lookup(self):
        keys = congruent_keys(40)
        decls = ''.join(f'fn k{i}() -> [{len(k)}]u8 {{ return {array(k)} }}\n' for i, k in enumerate(keys))
        first = ''.join(f'    let a{i} = k{i}()\n    if (try count(mut m, a{i}, {i + 1})) != {i + 1} {{ return {100 + i} }}\n'
                        for i in range(len(keys)))
        again = ''.join(f'    let b{i} = k{i}()\n    if (try count(mut m, b{i}, 2)) != {i + 3} {{ return {200 + i} }}\n'
                        for i in range(len(keys)))
        program = 'import "core:map"\n' + ERRORS + decls + f"""
fn bad() -> map.Error!u32 {{ fail map.Error.InvalidUtf8 }}
fn count(m: mut map.Map(u32), key: []u8, by: u32) -> map.Error!u32 {{
    let stored = mut try map.get_or_add(u32, mut m, key, 0)
    stored += by
    return stored
}}
fn run() -> map.Error!i32 {{
    mut heap = system_allocator()
    mut m = try map.new(u32, mut heap, 1)
{first}    if map.len(u32, m) != {len(keys)} {{ return 1 }}
    let before = live_allocations()
{again}    if live_allocations() != before {{ return 2 }}
    if map.len(u32, m) != {len(keys)} {{ return 3 }}
    let probe = k7()
    if (try map.get(u32, m, probe)) != 10 {{ return 4 }}
    try map.set(u32, mut m, probe, 40)
    if (try count(mut m, probe, 0)) != 40 {{ return 5 }}
    let broken = [2]u8 {{97, 255}}
    if count(mut m, broken, 1) != bad() {{ return 6 }}
    if map.len(u32, m) != {len(keys)} {{ return 7 }}
    return 0
}}
fn main() -> map.Error!void {{
    print(try run())
    print(live_allocations())
    return
}}
"""
        lines, live = self.run_main(program, 'counts.crk', limit=200000000)
        self.assertEqual((lines, live), (['0', '0'], 0))
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', self.folder / 'counts.crk', '--steps', '200000000'],
                             capture_output=True, timeout=300)
        self.assertEqual((run.returncode, run.stdout.splitlines()[:2]), (0, [b'0', b'0']), run.stderr.decode()[-500:])

    def test_get_or_add_returns_stored_value_in_one_lookup(self):
        program = """import "core:map"
fn added(m: mut map.Map(u64), key: []u8, value: u64) -> map.Error!u64 {
    return try map.get_or_add(u64, mut m, key, value)
}
fn run() -> map.Error!u64 {
    mut heap = system_allocator()
    mut m = try map.new(u64, mut heap, 1)
    let ab = [2]u8 {97, 98}
    let cd = [2]u8 {99, 100}
    let broken = [2]u8 {97, 255}
    let a: u64 = try map.get_or_add(u64, mut m, ab, 7)
    let b: u64 = try map.get_or_add(u64, mut m, ab, 9)
    let c: u64 = try map.get_or_add(u64, mut m, cd, 3)
    let d = added(mut m, broken, 5) catch 1
    return a * 10000 + b * 100 + c + d * 10 + (map.len(u64, m) as u64) * 1000000
}
fn main() -> map.Error!void {
    print(try run())
    print(live_allocations())
    return
}
"""
        lines, live = self.run_main(program, 'get_or_add.crk', limit=20000000)
        self.assertEqual((lines, live), (['2070713', '0'], 0))

    def test_a_few_removed_bytes_do_not_walk_a_large_index(self):
        # One key added and removed per round. Counted in interpreter steps: with
        # 8,192 index slots a round must cost about what it does with 16.
        def rounds(keys):
            def steps(count):
                ir = self.source('import "core:map"\n' + f"""fn go() -> map.Error!usize {{
    mut heap = system_allocator()
    mut m = try map.new(u8, mut heap, {keys})
    for _round in 0..{count} {{
        try map.add(mut m, "an 8byte", 1)
        assert(map.remove(mut m, "an 8byte"))
    }}
    return map.len(m)
}}
fn main() {{ assert_equal(go() catch 9, 0) }}
""", 'few.crk')
                vm = Interpreter(ir, limit=5000000)
                vm.run('main')
                return vm.steps
            return steps(200) - steps(0)
        small, large = rounds(8), rounds(4096)
        self.assertLess(large, 2 * small, (small, large))

    def test_long_churn_on_compiled_backends(self):
        # The churn of map-dense.crk, long enough to move entries through many
        # index growths and key compactions.
        text = (ROOT / 'tests/pass/map-dense.crk').read_text()
        self.assertIn('churn(16, 60)', text)
        ir = self.source(text.replace('churn(16, 60)', 'churn(700, 20000)')
                         + 'export extern "C" fn probe() -> bool { return churn(700, 20000) catch false }\n', 'churn.crk')
        out = self.folder / 'churn-native'
        build(ir, out, optimize=True, target='native')
        native = native_calls(out, [('probe', [])])[0]
        self.assertTrue(native)
        for engine, got in self.guests(ir, 'churn', [('probe', [])]).items():
            self.assertIn(got, ([{'value': '1'}], [{'value': 'true'}]), engine)

    def test_lookup_compares_inline_and_probes_in_a_call(self):
        source = MAP + """fn run() -> map.Error!u32 {
    mut heap = system_allocator()
    mut counts = try map.new(u32, mut heap, 0)
    let first = mut try map.get_or_add(mut counts, "a", 0)
    first += 1
    let second = mut try map.get_or_add(mut counts, "a", 0)
    second += 1
    return second
}
fn main() { print(run() catch 0) }
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'counts.crk'
            path.write_text(source)
            run = subprocess.run([sys.executable, ROOT / 'crank', 'build', path, '--target', 'native', '-o', Path(directory) / 'out'],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            code = (Path(directory) / 'out/module.c').read_text()
        self.assertRegex(code, r'UNI_LOOKUP uni_u8 u_function_core_map_holds_')
        self.assertRegex(code, r'noinline\)\) uni_u64 u_function_core_map_lookup_next_')

    def test_pass_fixture_exact_output(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', ROOT / 'tests/pass/map.crk'],
                             capture_output=True, timeout=120)
        self.assertEqual((run.returncode, run.stdout), (0, b'24\n2\n0\n'), run.stderr.decode())


if __name__ == '__main__':
    unittest.main()

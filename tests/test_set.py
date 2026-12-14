"""Insert-only core.set over a private Map(bool) (docs/reference/operational-contract.md
section 16). No removal or iteration in this slice."""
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
from crank_lang.interpreter.runtime import Interpreter
from test_map import congruent_keys, array, ascii_key
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
SET = 'import "core:set"\n'
ERRORS = """import "core:map" as maps
fn invalid() -> maps.Error!bool { fail maps.Error.InvalidUtf8 }
fn oom_b() -> maps.Error!bool { fail maps.Error.OutOfMemory }
"""


class SetTests(unittest.TestCase):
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
        vm = Interpreter(self.source(text, name), lines.append, **({'limit': limit} if limit else {}))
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

    def native(self, ir, name, export, argtypes=(), restype=ctypes.c_int64, args=()):
        out = self.folder / f'{name}-native'
        _, manifest = build(ir, out, optimize=True, target='native')
        fn = getattr(ctypes.CDLL(str(out / 'module.so')), manifest[export]['symbol'])
        fn.argtypes, fn.restype = list(argtypes), restype
        return fn(*args)

    def test_duplicates_return_false_without_allocating(self):
        # Every probe step returns a distinct negative code on failure.
        ir = self.source(SET + ERRORS + ascii_key() + """
fn run() -> maps.Error!i64 {
    mut heap = system_allocator()
    mut s = try set.create(mut heap, 2)
    mut i: u32 = 0
    while i < 40 {
        if !(try set.insert(mut s, view(key(i)))) { return -1 }
        i += 1
    }
    let live = live_allocations()
    i = 0
    while i < 40 {
        if try set.insert(mut s, view(key(i))) { return -2 }
        if live_allocations() != live { return -3 }
        i += 1
    }
    if set.size(mut s) != 40 { return -4 }
    // Empty key, then its duplicate.
    if !(try set.insert(mut s, view([0]u8 {}))) { return -5 }
    let after = live_allocations()
    if try set.insert(mut s, view([0]u8 {})) { return -6 }
    if live_allocations() != after or set.size(mut s) != 41 { return -7 }
    if !set.has(mut s, view([0]u8 {})) or set.has(mut s, view(key(40))) { return -8 }
    return set.size(mut s) as i64
}
export extern "C" fn probe() -> i64 { return run() catch -100 }
fn main() -> maps.Error!void {
    print(try run())
    print(live_allocations())
    return
}
""", 'dup.crk')
        lines = []
        vm = Interpreter(ir, lines.append)
        vm.run('main')
        self.assertEqual((lines, vm.live), (['41', '0'], 0))
        for engine, got in self.guests(ir, 'dup', [('probe', [])]).items():
            self.assertEqual(got, [{'value': '41'}], engine)

    def test_invalid_utf8_is_an_error_and_changes_nothing(self):
        ir = self.source(SET + ERRORS + """
fn run() -> maps.Error!i64 {
    mut heap = system_allocator()
    mut s = try set.create(mut heap, 0)
    if !(try set.insert(mut s, view([2]u8 {104, 105}))) { return -1 }
    let live = live_allocations()
    let bad = [6]u8 {195, 40, 192, 128, 104, 255}
    mut i: usize = 0
    while i < 6 {
        let word = bad[i..i + 2]
        if set.insert(mut s, word) != invalid() { return -2 }
        if live_allocations() != live or set.size(mut s) != 1 { return -3 }
        if set.has(mut s, word) { return -4 }
        i += 2
    }
    // A lone surrogate and an overlong form are also rejected.
    if set.insert(mut s, view([3]u8 {237, 160, 128})) != invalid() { return -5 }
    if set.insert(mut s, view([4]u8 {244, 144, 128, 128})) != invalid() { return -6 }
    if live_allocations() != live or set.size(mut s) != 1 { return -7 }
    // Valid multibyte keys work.
    if !(try set.insert(mut s, view([3]u8 {226, 130, 172}))) { return -8 }
    if try set.insert(mut s, view([3]u8 {226, 130, 172})) { return -9 }
    return set.size(mut s) as i64
}
export extern "C" fn probe() -> i64 { return run() catch -100 }
fn main() -> maps.Error!void {
    print(try run())
    return
}
""", 'invalid.crk')
        lines, live = self.run_main_ir(ir)
        self.assertEqual((lines, live), (['2'], 0))
        for engine, got in self.guests(ir, 'invalid', [('probe', [])]).items():
            self.assertEqual(got, [{'value': '2'}], engine)

    def run_main_ir(self, ir, limit=None):
        lines = []
        vm = Interpreter(ir, lines.append, **({'limit': limit} if limit else {}))
        vm.run('main')
        return lines, vm.live

    def test_stored_keys_are_independent_owned_copies(self):
        ir = self.source(SET + ERRORS + """
fn run() -> maps.Error!i64 {
    mut heap = system_allocator()
    mut s = try set.create(mut heap, 4)
    mut word = try buffer(u8, mut heap, 3)
    word[0] = 97
    word[1] = 98
    word[2] = 99
    if !(try set.insert(mut s, view(word))) { return -1 }
    word[1] = 120
    if !set.has(mut s, view([3]u8 {97, 98, 99})) { return -2 }
    if set.has(mut s, view(word)) { return -3 }
    let freed = move word
    if !set.has(mut s, view([3]u8 {97, 98, 99})) { return -4 }
    // Prefixes and extensions are distinct keys.
    if set.has(mut s, view([2]u8 {97, 98})) or set.has(mut s, view([4]u8 {97, 98, 99, 0})) { return -5 }
    if !(try set.insert(mut s, view([4]u8 {97, 98, 99, 0}))) { return -6 }
    return set.size(mut s) as i64
}
export extern "C" fn probe() -> i64 { return run() catch -100 }
fn main() -> maps.Error!void {
    print(try run())
    return
}
""", 'copy.crk')
        self.assertEqual(self.run_main_ir(ir), (['2'], 0))
        for engine, got in self.guests(ir, 'copy', [('probe', [])]).items():
            self.assertEqual(got, [{'value': '2'}], engine)

    def test_forced_collisions_and_growth(self):
        # Every key shares one bucket at all table sizes, so growth from
        # create(1) rehashes one long probe chain. test_map covers 240 keys;
        # 64 keeps the build well inside the clang timeout (the 1440-byte
        # literal took ~45 s across native and wasm) and still grows the table
        # several times from create(1).
        count = 64
        keys = congruent_keys(count)
        flat = b''.join(keys)
        absent = congruent_keys(count + 1)[-1]
        program = SET + ERRORS + f"""
fn words() -> [{len(flat)}]u8 {{
    return {array(flat)}
}}
fn run() -> maps.Error!i64 {{
    mut heap = system_allocator()
    mut s = try set.create(mut heap, 1)
    let all = words()
    mut i: usize = 0
    while i < {count} {{
        if !(try set.insert(mut s, all[i * 6..i * 6 + 6])) {{ return -1 }}
        i += 1
    }}
    let live = live_allocations()
    i = 0
    while i < {count} {{
        if !set.has(mut s, all[i * 6..i * 6 + 6]) {{ return -2 }}
        if try set.insert(mut s, all[i * 6..i * 6 + 6]) {{ return -3 }}
        i += 1
    }}
    if live_allocations() != live {{ return -4 }}
    if set.has(mut s, view({array(absent)})) {{ return -5 }}
    return set.size(mut s) as i64
}}
export extern "C" fn probe() -> i64 {{ return run() catch -100 }}
fn main() -> maps.Error!void {{
    print(try run())
    print(live_allocations())
    return
}}
"""
        ir = self.source(program, 'collide.crk')
        self.assertEqual(self.run_main_ir(ir, limit=200000000), ([str(count), '0'], 0))
        self.assertEqual(self.native(ir, 'collide', 'probe'), count)
        for engine, got in self.guests(ir, 'collide', [('probe', [])]).items():
            self.assertEqual(got, [{'value': str(count)}], engine)

    def test_create_limits(self):
        ir = self.source(SET + ERRORS + """
error Error { include maps.Error, Bad = "bad" }
fn too_large() -> Error!void { fail Error.MapTooLarge }
fn ok() -> Error!void { return }
fn made(n: usize) -> Error!void {
    mut heap = system_allocator()
    mut s = try set.create(mut heap, n)
    if set.size(mut s) != 0 { fail Error.Bad }
    if !(try set.insert(mut s, view([1]u8 {120}))) { fail Error.Bad }
    return
}
export extern "C" fn probe() -> i32 {
    if made(0) != ok() or made(3) != ok() { return -1 }
    if made(1048577) != too_large() { return -2 }
    if made(18446744073709551615) != too_large() { return -3 }
    if live_allocations() != 0 { return -4 }
    return 1
}
export extern "C" fn biggest() -> i32 {
    if made(1048576) == ok() { return 1 }
    return 0
}
fn main() -> maps.Error!void {
    print(probe())
    return
}
""", 'limits.crk')
        self.assertEqual(self.run_main_ir(ir), (['1'], 0))
        self.assertEqual(self.native(ir, 'limits', 'biggest', restype=ctypes.c_int32), 1)
        for engine, got in self.guests(ir, 'limits', [('probe', [])]).items():
            self.assertEqual(got, [{'value': '1'}], engine)

    def test_fixed_budget_failure_keeps_contents_and_recovers(self):
        # Three-page guests: fill until allocation failure; only that error may
        # occur, every acknowledged key stays present and the size is exact.
        ir = self.source(SET + ERRORS + """
error Error {
    include maps.Error,
    Duplicate = "duplicate",
    Lost = "lost",
    Phantom = "phantom",
    Size = "size",
    Dup = "dup",
    DupAlloc = "dup alloc",
}
fn key(i: u32) -> [5]u8 {
    return [5]u8 {107, (48 + i / 1000 % 10) as u8, (48 + i / 100 % 10) as u8,
                  (48 + i / 10 % 10) as u8, (48 + i % 10) as u8}
}
fn fill(s: mut set.Set, from: u32) -> Error!u32 {
    mut i = from
    while i < 9999 {
        let added = set.insert(mut s, view(key(i)))
        if added == oom_b() { return i }
        if !(try added) { fail Error.Duplicate }
        i += 1
    }
    return i
}
fn check(s: mut set.Set, count: u32) -> Error!void {
    mut i: u32 = 0
    while i < count {
        if !set.has(mut s, view(key(i))) { fail Error.Lost }
        i += 1
    }
    if set.has(mut s, view(key(count))) { fail Error.Phantom }
    if set.size(mut s) != count as usize { fail Error.Size }
    // Duplicates still answer false without allocating, even when full.
    let live = live_allocations()
    if count > 0 and (try set.insert(mut s, view(key(0)))) { fail Error.Dup }
    if live_allocations() != live { fail Error.DupAlloc }
    return
}
fn run() -> Error!i64 {
    mut heap = system_allocator()
    mut s = try set.create(mut heap, 1)
    let first = try fill(mut s, 0)
    try check(mut s, first)
    // Retrying at the failure point fails the same way and changes nothing.
    let again = try fill(mut s, first)
    try check(mut s, again)
    if again < first { return -1 }
    return first as i64
}
export extern "C" fn probe() -> i64 {
    let got = run() catch -100
    if live_allocations() != 0 { return -200 }
    return got
}
""", 'budget.crk')
        results = self.guests(ir, 'budget', [('probe', [])] * 3, pages=3)
        for engine, got in results.items():
            values = [int(row['value']) for row in got]
            self.assertTrue(all(v >= 50 for v in values), (engine, values))

    def test_internals_stay_private(self):
        base = SET + 'import "core:map"\nfn main() -> map.Error!void {\n    mut heap = system_allocator()\n    mut s = try set.create(mut heap, 1)\n'
        for body in ['    let m = s.members\n', '    s.members = s.members\n',
                     '    print(s.members)\n',
                     '    let set.Set {members: m} = move s\n']:
            self.rejected(base + body + '    return\n}\n', {'E206'})
        self.rejected(SET + 'import "core:map"\n'
                            'fn main() -> map.Error!void {\n    mut heap = system_allocator()\n'
                            '    let s = set.Set {members: try map.new(bool, mut heap, 1)}\n'
                            '    return\n'
                            '}\n', {'E206'})
        self.rejected('import "core:set"\nfn main() { let private = set.duplicate() }\n', {'E204'})

    def test_only_duplicate_key_maps_to_false(self):
        # Every other Map.add error (allocation failed, map too large) must
        # propagate; the budget test observes allocation failure as an error.
        source = (ROOT / 'core/set.crk').read_text()
        body = source[source.index('export fn insert'):source.index('export fn has')]
        self.assertIn('fn duplicate() -> map.Error!void { fail map.Error.DuplicateKey }', source)
        self.assertEqual(body.count('add(mut set.members, key, true)'), 1)
        self.assertIn('if added == duplicate() { return false }', body)
        self.assertIn('try added', body)
        self.assertNotIn('catch', body)

    def test_pass_fixture_exact_output(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', ROOT / 'tests/pass/set.crk'],
                             capture_output=True, timeout=60)
        self.assertEqual((run.returncode, run.stdout), (0, b'3\nfalse\ntrue\n2\n0\n'), run.stderr)


if __name__ == '__main__':
    unittest.main()

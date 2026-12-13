"""Independent Map/Set extraction and allocation-free update checks."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build, native_call
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Cell, Interpreter
from test_map import congruent_keys, array
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]

class CollectionRemovalTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    def compare(self, ir, expected, pages=None):
        vm = Interpreter(ir, limit=5000000)
        for _ in range(3):
            self.assertEqual(vm.run('probe'), expected)
            self.assertEqual(vm.live, 0)
        calls = [('probe', [])] * 3
        wanted = [{'value': str(expected)}] * 3
        for engine in ('direct', 'clang'):
            with tempfile.TemporaryDirectory() as folder:
                if engine == 'direct':
                    build_direct(ir, folder, **({'wasm_memory_pages': pages} if pages else {}))
                else:
                    build(ir, folder, target='native', optimize=True)
                    for _ in range(3):
                        self.assertEqual(native_call(folder, 'probe', []), expected)
                    build(ir, folder, target='wasm', optimize=True,
                          **({'wasm_memory_pages': pages} if pages else {}))
                self.assertEqual(self.execute(Path(folder), calls), wanted)

    def test_owned_map_and_set_remove_reuse(self):
        for path, want in [('map-removal.crk', 42), ('set-removal.crk', 23)]:
            with self.subTest(path=path):
                self.compare(checked(ROOT / 'tests/pass' / path), want, pages=2)

    def test_collisions_survive_update_and_swapped_removal(self):
        keys = congruent_keys(32)
        declarations = ''.join(f'fn key{i}() -> [{len(k)}]u8 {{ return {array(k)} }}\n'
                               for i, k in enumerate(keys))
        body = ''.join(f'try add(i32, mut table, key{i}().view(), {i})\n' for i in range(len(keys)))
        for i in range(len(keys)):
            if i % 2:
                body += f'assert(remove(i32, mut table, key{i}().view()))\n'
            else:
                body += f'assert_eq(try update(i32, mut table, key{i}().view(), {i+1000}), {i})\n'
        body += 'assert_eq(len(i32, mut table), 16)\n'
        for i in reversed(range(len(keys))):
            if i % 2:
                body += f'assert(!contains(i32, mut table, key{i}().view()))\n'
            else:
                body += f'assert_eq(try take(i32, mut table, key{i}().view()), {i+1000})\n'
        body += 'assert_eq(len(i32, mut table), 0)\nreturn 31\n'
        source = 'import core.map.{new,add,update,take,remove,contains,len}\n' + declarations + '''
fn work() -> !i32 {
    mut table = try new(i32, 1)
''' + body + '''}
export extern "C" fn probe() -> i32 {
    let answer = work() catch -1
    assert_eq(live_allocations(), 0)
    return answer
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'collisions.crk'
            path.write_text(source)
            self.compare(checked(path), 31)

    def test_mutations_succeed_with_exhausted_guest_heap(self):
        # Reserve owners and filler slots first. A failed minimum-size allocation
        # proves each operation starts with no usable guest heap allocation.
        source = """import core.map.{Map,new,add,take,update,remove,contains,len}
import core.set.{Set,create,insert,has,size}
import set_removal.{erase}
type Hog { bytes: Buffer(u8) }
fn oom() -> !void { return fail("allocation failed") }
fn grab(hogs: mut Buffer(Hog), count: usize) -> !void {
    let chunk = try buffer(u8, count)
    try buffer_push(mut hogs, Hog {bytes: move chunk})
    return
}
fn exhaust(hogs: mut Buffer(Hog)) -> !void {
    while hogs.len < 1024 {
        let result = grab(mut hogs, 1)
        if result == oom() { return }
        try result
    }
    return fail("filler full")
}
fn run() -> !i32 {
    mut hogs = try buffer_reserve(Hog, 1024)
    mut table = try new(Buffer(u8), 1)
    try add(Buffer(u8), mut table, [1]u8 {97}.view(), try buffer_fill(2, 7 as u8))
    try add(Buffer(u8), mut table, [1]u8 {98}.view(), try buffer_fill(2, 8 as u8))
    try add(Buffer(u8), mut table, [1]u8 {99}.view(), try buffer_fill(2, 9 as u8))
    mut words = try create(1)
    assert(try insert(mut words, [1]u8 {97}.view()))
    assert(try insert(mut words, [1]u8 {98}.view()))
    let offered = try buffer_fill(2, 42 as u8)
    while hogs.len < 256 {
        let result = grab(mut hogs, 1024)
        if result == oom() { break }
        try result
    }
    try exhaust(mut hogs)
    let live = live_allocations()
    assert(!remove(Buffer(u8), mut table, [1]u8 {255}.view()))
    assert(!erase(mut words, [1]u8 {255}.view()))
    assert(!erase(mut words, [1]u8 {100}.view()))
    assert_eq(len(Buffer(u8), mut table), 3)
    assert_eq(size(mut words), 2)
    assert_eq(live_allocations(), live)
    let old = try update(Buffer(u8), mut table, [1]u8 {97}.view(), move offered)
    assert_eq(live_allocations(), live)
    assert_eq(old.len, 2)
    assert_eq(old[0], 7)
    assert_eq(old[1], 7)
    assert_eq(len(Buffer(u8), mut table), 3)
    try exhaust(mut hogs)
    let moved = try take(Buffer(u8), mut table, [1]u8 {97}.view())
    assert_eq(moved.len, 2)
    assert_eq(moved[0], 42)
    assert_eq(moved[1], 42)
    assert(!contains(Buffer(u8), mut table, [1]u8 {97}.view()))
    assert_eq(len(Buffer(u8), mut table), 2)
    try exhaust(mut hogs)
    assert(remove(Buffer(u8), mut table, [1]u8 {98}.view()))
    assert_eq(len(Buffer(u8), mut table), 1)
    assert(contains(Buffer(u8), mut table, [1]u8 {99}.view()))
    try exhaust(mut hogs)
    assert(erase(mut words, [1]u8 {97}.view()))
    assert_eq(size(mut words), 1)
    assert(has(mut words, [1]u8 {98}.view()))
    assert(!has(mut words, [1]u8 {97}.view()))
    return 42
}
export extern "C" fn probe() -> i32 {
    let result = run() catch -1
    assert_eq(live_allocations(), 0)
    return result
}
fn main() {}
"""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'set_removal.crk').write_text(
                'import core.set.{Set,remove}\n'
                'export fn erase(words: mut Set, key: []u8) -> bool {\n'
                '    return remove(mut words, key)\n}\n')
            path = Path(folder) / 'exhausted.crk'
            path.write_text(source)
            ir = checked(path)
            # Exhaustion is meaningful only in fixed-budget Wasm guests. Repeat
            # on each instance to check that cleanup permits normal recovery.
            for engine in ('direct', 'clang'):
                for pages in (2, 3):
                    with self.subTest(engine=engine, pages=pages):
                        out = Path(folder) / f'{engine}-{pages}'
                        if engine == 'direct':
                            build_direct(ir, out, wasm_memory_pages=pages)
                        else:
                            build(ir, out, target='wasm', optimize=True,
                                  wasm_memory_pages=pages)
                        self.assertEqual(self.execute(out, [('probe', [])] * 3),
                                         [{'value': '42'}] * 3)

    def test_successful_mutations_do_not_request_allocation(self):
        # Prepare both the table and offered owner before installing the guard.
        source = '''import core.map.{Map,new,add,take,update,remove,len}
fn make() -> !Map(Buffer(u8)) {
    mut table = try new(Buffer(u8), 1)
    try add(Buffer(u8), mut table, [1]u8 {97}.view(), try buffer_fill(2, 7 as u8))
    try add(Buffer(u8), mut table, [1]u8 {98}.view(), try buffer_fill(2, 8 as u8))
    return move table
}
fn offer() -> !Buffer(u8) { return buffer_fill(2, 9 as u8) }
fn edit(table:mut Map(Buffer(u8)), value:Buffer(u8)) -> !i32 {
    let old = try update(Buffer(u8), mut table, [1]u8 {97}.view(), move value)
    assert_eq(old[0], 7)
    let moved = try take(Buffer(u8), mut table, [1]u8 {97}.view())
    assert_eq(moved[0], 9)
    assert(remove(Buffer(u8), mut table, [1]u8 {98}.view()))
    assert_eq(len(Buffer(u8), mut table), 0)
    return 17
}
fn discard(table:Map(Buffer(u8))) {}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'noalloc.crk'
            path.write_text(source)
            ir = checked(path)
            vm = Interpreter(ir)
            table = vm.run('make').value
            value = vm.run('offer').value
            original = vm.expr
            allocating = {'buffer', 'buffer_fill', 'buffer_reserve', 'buffer_grow', 'clone',
                          'bytebuf_with_capacity', 'bytebuf_reserve', 'bytebuf_append_slice'}
            def guarded(node):
                if node.kind == 'call' and node.children[0].value in allocating:
                    self.fail(f'unexpected allocation path: {node.children[0].value}')
                return original(node)
            with patch.object(vm, 'expr', guarded):
                got = vm.invoke(ir.functions['edit'], {'table': Cell(table), 'value': Cell(value)})
            self.assertIsNone(got.error)
            self.assertEqual(got.value, 17)
            vm.invoke(ir.functions['discard'], {'table': Cell(table)})
            self.assertEqual(vm.live, 0)

if __name__ == '__main__':
    unittest.main()

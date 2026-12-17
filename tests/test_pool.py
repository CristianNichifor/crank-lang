"""Generational pool handle, borrowing, cleanup, and failure contracts."""
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter, Result


ROOT = Path(__file__).resolve().parents[1]


class PoolTests(unittest.TestCase):
    def test_handles_swap_mapping_and_owning_cleanup(self):
        ir = checked(ROOT / 'tests/pass/pool.crk')
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), 3)
        self.assertEqual(vm.live, 0)
        self.assertEqual(vm.run('probe'), 3)
        self.assertEqual(vm.live, 0)

    def test_failed_insert_leaves_logical_pool_unchanged(self):
        source = '''
import "core:pool" as core_pool
import "base:mem"

error Error { include mem.Error, include core_pool.Error }

fn try_insert(pool: mut core_pool.Pool(Buffer(u8)), offered: Buffer(u8)) -> Error!void {
    let handle = try core_pool.insert(Buffer(u8), mut pool, move offered)
    return
}
fn value(byte: u8) -> Error!Buffer(u8) {
    mut heap = system_allocator()
    mut result = try buffer(u8, mut heap, 1)
    result[0] = byte
    return move result
}
fn probe() -> Error!i32 {
    mut heap = system_allocator()
    mut pool = try core_pool.new(Buffer(u8), mut heap)
    try_insert(mut pool, try value(17)) catch assert(true)
    assert_equal(core_pool.len(Buffer(u8), pool), 0)
    assert_equal(live_allocations(), 1)
    let handle = try core_pool.insert(Buffer(u8), mut pool, try value(19))
    assert_equal(core_pool.len(Buffer(u8), pool), 1)
    assert_equal((try core_pool.get(Buffer(u8), pool, handle))[0], 19)
    return 1
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'failure.crk'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        real_call = vm.call
        pushes = 0

        # The slot goes in first, so the second push is the item's: its
        # refusal has to take the slot back.
        def fail_second_push(node):
            nonlocal pushes
            name, _ = vm.checker.call_parts(node)
            if name == 'buffer_push':
                pushes += 1
                if pushes == 2:
                    return Result(error='allocation failed')
            return real_call(node)

        vm.call = fail_second_push
        self.assertEqual(vm.run('probe'), Result(1))
        self.assertEqual(pushes, 4)
        self.assertEqual(vm.live, 0)

    def test_failed_insert_preserves_existing_entries_and_drops_offered_owner(self):
        source = '''
import "core:pool" as core_pool
import "base:mem"

error Error { include mem.Error, include core_pool.Error }

fn value(byte: u8) -> Error!Buffer(u8) {
    mut heap = system_allocator()
    mut result = try buffer(u8, mut heap, 1)
    result[0] = byte
    return move result
}
fn insert_owned(pool: mut core_pool.Pool(Buffer(u8)), offered: Buffer(u8)) -> Error!void {
    let handle = try core_pool.insert(Buffer(u8), mut pool, move offered)
    return
}
fn probe() -> Error!i32 {
    mut heap = system_allocator()
    mut pool = try core_pool.new(Buffer(u8), mut heap)
    let first = try core_pool.insert(Buffer(u8), mut pool, try value(11))
    let before = live_allocations()
    insert_owned(mut pool, try value(22)) catch assert(true)
    assert_equal(core_pool.len(Buffer(u8), pool), 1)
    assert(core_pool.contains(Buffer(u8), pool, first))
    assert_equal((try core_pool.get(Buffer(u8), pool, first))[0], 11)
    assert_equal(live_allocations(), before)
    let second = try core_pool.insert(Buffer(u8), mut pool, try value(33))
    assert_equal(core_pool.len(Buffer(u8), pool), 2)
    assert_equal((try core_pool.get(Buffer(u8), pool, first))[0], 11)
    assert_equal((try core_pool.get(Buffer(u8), pool, second))[0], 33)
    return 1
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'nonempty-failure.crk'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        real_call = vm.call
        pushes = 0

        def fail_fourth_push(node):
            nonlocal pushes
            name, _ = vm.checker.call_parts(node)
            if name == 'buffer_push':
                pushes += 1
                if pushes == 4:
                    return Result(error='allocation failed')
            return real_call(node)

        vm.call = fail_fourth_push
        self.assertEqual(vm.run('probe'), Result(1))
        self.assertEqual(pushes, 6)
        self.assertEqual(vm.live, 0)

    def test_empty_buffer_owner_survives_insert_remove_and_reuse(self):
        source = '''
import "core:pool" as core_pool
import "base:mem"

error Error { include mem.Error, include core_pool.Error }

fn probe() -> Error!i32 {
    mut heap = system_allocator()
    mut pool = try core_pool.new(Buffer(u8), mut heap)
    let first = try core_pool.insert(Buffer(u8), mut pool, try buffer(u8, mut heap, 0))
    assert_equal(core_pool.len(Buffer(u8), pool), 1)
    assert_equal((try core_pool.get(Buffer(u8), pool, first)).len, 0)
    let removed = try core_pool.remove(Buffer(u8), mut pool, first)
    assert_equal(removed.len, 0)
    assert(!core_pool.contains(Buffer(u8), pool, first))
    let second = try core_pool.insert(Buffer(u8), mut pool, try buffer(u8, mut heap, 0))
    assert(core_pool.contains(Buffer(u8), pool, second))
    assert(!core_pool.contains(Buffer(u8), pool, first))
    assert_equal((try core_pool.get(Buffer(u8), pool, second)).len, 0)
    assert_equal(core_pool.len(Buffer(u8), pool), 1)
    return 2
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'empty-owner.crk'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), Result(2))
        self.assertEqual(vm.live, 0)

    def test_view_record_is_refused_where_the_pool_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'main.crk')
            path.write_text('import "core:pool"\ntype Sl { s: []u8 }\n'
                            'fn count(p: ref pool.Pool(Sl)) -> usize { return pool.len(p) }\nfn main() {}\n')
            with self.assertRaises(Fault) as caught: checked(path)
        found = caught.exception.diagnostic
        self.assertEqual((found.code, found.token.line), ('E713', 3))
        self.assertIn('field items of Pool(Sl)', found.message)

    def test_handle_fields_are_private(self):
        path = ROOT / 'tests/reject/pool-handle-fields-private.crk'
        with self.assertRaises(Fault) as caught:
            checked(path)
        self.assertEqual(caught.exception.diagnostic.code, 'E206')

    def test_borrow_blocks_removal(self):
        path = ROOT / 'tests/reject/pool-borrow-blocks-remove.crk'
        with self.assertRaises(Fault) as caught:
            checked(path)
        self.assertEqual(caught.exception.diagnostic.code, 'E172')

    def test_replace_preserves_handle_and_invalid_replace_drops_offered_owner(self):
        source = '''
import "core:pool" as core_pool
import "base:mem"

pub error Error { include mem.Error, include core_pool.Error }

fn missing() -> Error!void { fail Error.InvalidHandle }
fn bytes(value: u8) -> Error!Buffer(u8) {
    mut heap = system_allocator()
    mut result = try buffer(u8, mut heap, 1)
    result[0] = value
    return move result
}
fn rejected(pool: mut core_pool.Pool(Buffer(u8)), handle: core_pool.Handle) -> Error!void {
    let discarded = try core_pool.replace(Buffer(u8), mut pool, handle, try bytes(9))
    return
}
fn work() -> Error!i32 {
    mut heap = system_allocator()
    mut pool = try core_pool.new(Buffer(u8), mut heap)
    mut other = try core_pool.new(Buffer(u8), mut heap)
    let handle = try core_pool.insert(Buffer(u8), mut pool, try bytes(3))
    let foreign = try core_pool.insert(Buffer(u8), mut other, try bytes(8))
    let old = try core_pool.replace(Buffer(u8), mut pool, handle, try bytes(7))
    assert_equal(old[0], 3)
    assert(core_pool.contains(Buffer(u8), pool, handle))
    assert_equal((try core_pool.get(Buffer(u8), pool, handle))[0], 7)
    assert_equal(core_pool.len(Buffer(u8), pool), 1)
    let before_invalid = live_allocations()
    assert(rejected(mut pool, foreign) == missing())
    assert_equal(live_allocations(), before_invalid)
    assert(core_pool.contains(Buffer(u8), pool, handle))
    assert_equal((try core_pool.get(Buffer(u8), pool, handle))[0], 7)
    assert_equal(core_pool.len(Buffer(u8), pool), 1)
    return 1
}
export extern "C" fn probe() -> i32 {
    let result = work() catch -1
    assert_equal(live_allocations(), 0)
    return result
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'replace.crk'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), 1)
        self.assertEqual(vm.live, 0)

    def test_max_generation_retires_slot_without_aba(self):
        from crank_lang.interpreter.runtime import Cell

        source = '''
import "core:pool" as core_pool
import "base:mem"

error Error { include mem.Error, include core_pool.Error }

fn make() -> Error!core_pool.Pool(i32) {
    mut heap = system_allocator()
    mut pool = try core_pool.new(i32, mut heap)
    return move pool
}
fn add(pool: mut core_pool.Pool(i32), value: i32) -> Error!core_pool.Handle {
    return try core_pool.insert(i32, mut pool, value)
}
fn erase(pool: mut core_pool.Pool(i32), handle: core_pool.Handle) -> Error!i32 {
    return try core_pool.remove(i32, mut pool, handle)
}
fn has(pool: ref core_pool.Pool(i32), handle: core_pool.Handle) -> bool {
    return core_pool.contains(i32, pool, handle)
}
fn discard(pool: core_pool.Pool(i32)) {}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'retirement.crk'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        pool = vm.run('make').value
        old = vm.invoke(ir.functions['add'], {'pool': Cell(pool), 'value': Cell(41)}).value

        # Test-only runtime state injection: no production API exposes slot internals.
        slot = pool['slots'][old['slot']]
        slot['generation'] = (1 << 64) - 1
        old['generation'] = (1 << 64) - 1
        self.assertTrue(vm.invoke(ir.functions['has'], {
            'pool': Cell(pool), 'handle': Cell(old)}))
        removed = vm.invoke(ir.functions['erase'], {
            'pool': Cell(pool), 'handle': Cell(old)})
        self.assertIsNone(removed.error, removed.error)
        self.assertEqual(removed.value, 41)
        self.assertTrue(pool['slots'][old['slot']]['retired'])
        self.assertFalse(vm.invoke(ir.functions['has'], {
            'pool': Cell(pool), 'handle': Cell(old)}))

        new_handle = vm.invoke(ir.functions['add'], {
            'pool': Cell(pool), 'value': Cell(52)}).value
        self.assertNotEqual(new_handle['slot'], old['slot'])
        self.assertFalse(vm.invoke(ir.functions['has'], {
            'pool': Cell(pool), 'handle': Cell(old)}))
        self.assertTrue(vm.invoke(ir.functions['has'], {
            'pool': Cell(pool), 'handle': Cell(new_handle)}))
        vm.invoke(ir.functions['discard'], {'pool': Cell(pool)})
        self.assertEqual(vm.live, 0)


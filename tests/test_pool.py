"""Generational pool handle, borrowing, cleanup, and failure contracts."""
import tempfile
import unittest
from pathlib import Path

from conformance import checked
from frontend import Fault
from runtime import Interpreter, Result


ROOT = Path(__file__).resolve().parents[1]


class PoolTests(unittest.TestCase):
    def test_handles_swap_mapping_and_owning_cleanup(self):
        ir = checked(ROOT / 'tests/pass/pool.uni')
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), 3)
        self.assertEqual(vm.live, 0)
        self.assertEqual(vm.run('probe'), 3)
        self.assertEqual(vm.live, 0)

    def test_failed_insert_leaves_logical_pool_unchanged(self):
        source = '''
import core.pool.{Pool,new,insert,get_ref,len}
fn try_insert(pool: mut Pool(Buffer(u8)), offered: Buffer(u8)) -> !void {
    let handle = try insert(Buffer(u8), mut pool, move offered)
    return
}
fn value(byte: u8) -> !Buffer(u8) {
    mut result = try buffer(u8, 1)
    result[0] = byte
    return move result
}
fn probe() -> !i32 {
    mut pool = try new(Buffer(u8))
    try_insert(mut pool, try value(17)) catch assert(true)
    assert_eq(len(Buffer(u8), pool), 0)
    assert_eq(live_allocations(), 1)
    let handle = try insert(Buffer(u8), mut pool, try value(19))
    assert_eq(len(Buffer(u8), pool), 1)
    assert_eq((try get_ref(Buffer(u8), pool, handle))[0], 19)
    return 1
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'failure.uni'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        real_call = vm.call
        grows = 0

        def fail_second_growth(node):
            nonlocal grows
            name, _ = vm.checker.call_parts(node)
            if name == 'buffer_grow':
                grows += 1
                if grows == 2:
                    return Result(error='allocation failed')
            return real_call(node)

        vm.call = fail_second_growth
        self.assertEqual(vm.run('probe'), Result(1))
        self.assertEqual(grows, 3)
        self.assertEqual(vm.live, 0)

    def test_failed_insert_preserves_existing_entries_and_drops_offered_owner(self):
        source = '''
import core.pool.{Pool,new,insert,get_ref,len,contains}
fn value(byte: u8) -> !Buffer(u8) {
    mut result = try buffer(u8, 1)
    result[0] = byte
    return move result
}
fn insert_owned(pool: mut Pool(Buffer(u8)), offered: Buffer(u8)) -> !void {
    let handle = try insert(Buffer(u8), mut pool, move offered)
    return
}
fn probe() -> !i32 {
    mut pool = try new(Buffer(u8))
    let first = try insert(Buffer(u8), mut pool, try value(11))
    let before = live_allocations()
    insert_owned(mut pool, try value(22)) catch assert(true)
    assert_eq(len(Buffer(u8), pool), 1)
    assert(contains(Buffer(u8), pool, first))
    assert_eq((try get_ref(Buffer(u8), pool, first))[0], 11)
    assert_eq(live_allocations(), before)
    let second = try insert(Buffer(u8), mut pool, try value(33))
    assert_eq(len(Buffer(u8), pool), 2)
    assert_eq((try get_ref(Buffer(u8), pool, first))[0], 11)
    assert_eq((try get_ref(Buffer(u8), pool, second))[0], 33)
    return 1
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'nonempty-failure.uni'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        real_call = vm.call
        grows = 0

        def fail_fourth_growth(node):
            nonlocal grows
            name, _ = vm.checker.call_parts(node)
            if name == 'buffer_grow':
                grows += 1
                if grows == 4:
                    return Result(error='allocation failed')
            return real_call(node)

        vm.call = fail_fourth_growth
        self.assertEqual(vm.run('probe'), Result(1))
        self.assertEqual(grows, 5)
        self.assertEqual(vm.live, 0)

    def test_empty_buffer_owner_survives_insert_remove_and_reuse(self):
        source = '''
import core.pool.{Pool,new,insert,get_ref,remove,contains,len}
fn probe() -> !i32 {
    mut pool = try new(Buffer(u8))
    let first = try insert(Buffer(u8), mut pool, try buffer(u8, 0))
    assert_eq(len(Buffer(u8), pool), 1)
    assert_eq((try get_ref(Buffer(u8), pool, first)).len, 0)
    let removed = try remove(Buffer(u8), mut pool, first)
    assert_eq(removed.len, 0)
    assert(!contains(Buffer(u8), pool, first))
    let second = try insert(Buffer(u8), mut pool, try buffer(u8, 0))
    assert(contains(Buffer(u8), pool, second))
    assert(!contains(Buffer(u8), pool, first))
    assert_eq((try get_ref(Buffer(u8), pool, second)).len, 0)
    assert_eq(len(Buffer(u8), pool), 1)
    return 2
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'empty-owner.uni'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), Result(2))
        self.assertEqual(vm.live, 0)

    def test_handle_fields_are_private(self):
        path = ROOT / 'tests/reject/pool-handle-fields-private.uni'
        with self.assertRaises(Fault) as caught:
            checked(path)
        self.assertEqual(caught.exception.diagnostic.code, 'E206')

    def test_borrow_blocks_removal(self):
        path = ROOT / 'tests/reject/pool-borrow-blocks-remove.uni'
        with self.assertRaises(Fault) as caught:
            checked(path)
        self.assertEqual(caught.exception.diagnostic.code, 'E172')

    def test_replace_preserves_handle_and_invalid_replace_drops_offered_owner(self):
        source = '''
import core.pool.{Pool,Handle,new,insert,contains,get_ref,replace,len}
fn missing() -> !void { return fail("invalid handle") }
fn bytes(value: u8) -> !Buffer(u8) {
    mut result = try buffer(u8, 1)
    result[0] = value
    return move result
}
fn rejected(pool: mut Pool(Buffer(u8)), handle: Handle) -> !void {
    let discarded = try replace(Buffer(u8), mut pool, handle, try bytes(9))
    return
}
fn work() -> !i32 {
    mut pool = try new(Buffer(u8))
    mut other = try new(Buffer(u8))
    let handle = try insert(Buffer(u8), mut pool, try bytes(3))
    let foreign = try insert(Buffer(u8), mut other, try bytes(8))
    let old = try replace(Buffer(u8), mut pool, handle, try bytes(7))
    assert_eq(old[0], 3)
    assert(contains(Buffer(u8), pool, handle))
    assert_eq((try get_ref(Buffer(u8), pool, handle))[0], 7)
    assert_eq(len(Buffer(u8), pool), 1)
    let before_invalid = live_allocations()
    assert(rejected(mut pool, foreign) == missing())
    assert_eq(live_allocations(), before_invalid)
    assert(contains(Buffer(u8), pool, handle))
    assert_eq((try get_ref(Buffer(u8), pool, handle))[0], 7)
    assert_eq(len(Buffer(u8), pool), 1)
    return 1
}
export fn probe() -> i32 {
    let result = work() catch -1
    assert_eq(live_allocations(), 0)
    return result
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'replace.uni'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        self.assertEqual(vm.run('probe'), 1)
        self.assertEqual(vm.live, 0)

    def test_max_generation_retires_slot_without_aba(self):
        from runtime import Cell

        source = '''
import core.pool.{Pool,Handle,new,insert,remove,contains}
fn make() -> !Pool(i32) {
    mut pool = try new(i32)
    return move pool
}
fn add(pool: mut Pool(i32), value: i32) -> !Handle {
    return try insert(i32, mut pool, value)
}
fn erase(pool: mut Pool(i32), handle: Handle) -> !i32 {
    return try remove(i32, mut pool, handle)
}
fn has(pool: ref Pool(i32), handle: Handle) -> bool {
    return contains(i32, pool, handle)
}
fn discard(pool: Pool(i32)) {}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'retirement.uni'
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


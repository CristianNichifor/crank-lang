"""Slab elements read in place, niche literals stored as one word, fused slab pushes."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.backends.shared.wasm_binary import OP
from crank_lang.backends.direct_wasm.wasm_code import decode
import test_arena_domains as helpers
from test_wasm_stable_views import copy_counts

TREE = '''import "base:mem"

pub error Error { include mem.Error, include mem.SlabError }

enum Child { None, Some(Id(Node)) }
type Node { left: Child, right: Child }
fn build(nodes: mut Slab(Node), depth: i32) -> Error!Id(Node) {
    let id = try slab_push(mut nodes, Node {left: Child.None, right: Child.None})
    if depth > 0 {
        let left = try build(mut nodes, depth - 1)
        let right = try build(mut nodes, depth - 1)
        nodes[id].left = Child.Some(left)
        nodes[id].right = Child.Some(right)
    }
    return id
}
fn check(nodes: ref Slab(Node), id: Id(Node)) -> usize {
    let node = nodes[id]
    match node.left {
        Child.None { return 1 }
        Child.Some(left) {
            match node.right {
                Child.None { return 1 }
                Child.Some(right) { return 1 + check(nodes, left) + check(nodes, right) }
            }
        }
    }
}
// A writable slab keeps the copy: the binding must not see the later store.
fn detach(nodes: mut Slab(Node), id: Id(Node)) -> usize {
    let before = nodes[id]
    nodes[id].left = Child.None
    mut seen: usize = 0
    match before.left { Child.None {} Child.Some(left) { seen = 10 } }
    match nodes[id].left { Child.None { seen += 1 } Child.Some(left) { seen += 100 } }
    return seen
}
fn run() -> Error!usize {
    mut heap = system_allocator()
    mut nodes = try slab_reserve(Node, mut heap, 31)
    let root = try build(mut nodes, 4)
    let counted = check(nodes, root)
    let detached = detach(mut nodes, root)
    return counted + nodes.len * 1000 + detached * 100000 + check(nodes, root) * 10000000
}
fn overflow() -> Error!usize {
    mut heap = system_allocator()
    mut nodes = try slab_reserve(Node, mut heap, 6)
    let root = try build(mut nodes, 2)
    return check(nodes, root)
}
export extern "C" fn probe() -> usize { return run() catch 0 }
export extern "C" fn full() -> usize { return overflow() catch 77 }
export fn both() -> usize { return (run() catch 0) + (overflow() catch 77) }
'''
EXPECTED = 31 + 31 * 1000 + 11 * 100000 + 1 * 10000000


class PushFieldTests(unittest.TestCase):
    def stage(self, fields):
        emitter = object.__new__(MemoryEmitter)
        emitter.locals, emitter.param_count = [], 0
        emitter.expr = lambda node: node.word
        emitter.niche_word = lambda node: memory.const(-1, 'i32')
        return emitter.capture_push_fields([
            (SimpleNamespace(attrs={'resolved': memory.Ty(name)}, word=word), offset,
             memory.Ty('u32' if name == 'Child' else name)) for offset, name, word in fields])

    def test_adjacent_constant_fields_need_one_store_and_no_locals(self):
        zero = memory.const(0, 'i32')
        code, stores = self.stage([(0, 'Child', None), (4, 'Child', None),
                                   (8, 'i32', zero), (12, 'u32', zero)])
        self.assertEqual(code, b'')
        self.assertEqual(stores, [(memory.const(-1, 'i64'), 0, memory.Ty('u64')),
                                  (memory.const(0, 'i64'), 8, memory.Ty('u64'))])

    def test_only_matching_adjacent_words_fold_and_dynamic_fields_keep_order(self):
        zero, first, second = memory.const(0, 'i32'), memory.local_get(8), memory.local_get(9)
        code, stores = self.stage([(0, 'Child', None), (4, 'i32', zero), (12, 'i32', zero),
                                   (8, 'i32', first), (16, 'u8', zero), (17, 'u8', second)])
        self.assertEqual(code, first + memory.local_set(0) + zero + memory.local_set(1)
                         + second + memory.local_set(2))
        self.assertEqual([offset for _, offset, _ in stores], [0, 4, 12, 8, 16, 17])
        self.assertEqual([word for word, _, _ in stores[3:]], [memory.local_get(i) for i in range(3)])


class SlabPlaceTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_tree_agrees_across_backends(self):
        self.compare(TREE, EXPECTED)

    def test_full_slab_propagates_from_the_fused_push(self):
        self.compare(TREE.replace('export extern "C" fn probe() -> usize { return run() catch 0 }', '')
                     .replace('export extern "C" fn full()', 'export extern "C" fn probe()').replace('export fn both() -> usize { return (run() catch 0) + (overflow() catch 77) }', ''), 77)

    def test_copied_elements_produce_identical_results(self):
        ir = self.compile(TREE)
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(MemoryEmitter, 'plain_alias', lambda *args: False):
            build_direct(ir, temporary)
            self.assertEqual(self.execute(Path(temporary), [('probe', []), ('full', [])]),
                             [{'value': str(EXPECTED)}, {'value': '77'}])
        with tempfile.TemporaryDirectory() as temporary:
            build_direct(ir, temporary)
            self.assertEqual(self.execute(Path(temporary), [('probe', []), ('full', [])]),
                             [{'value': str(EXPECTED)}, {'value': '77'}])

    def test_only_quiet_ref_elements_are_read_in_place(self):
        ir = self.compile(TREE)
        counts = copy_counts(ir, ('build', 'check', 'detach'))
        self.assertEqual({name: found.get('memory.copy', 0) for name, found in counts.items()},
                         {'build': 0, 'check': 0, 'detach': 0})
        self.assertEqual(counts['check']['frame_bytes'], 0)
        self.assertEqual(counts['build']['frame_bytes'], 0)
        self.assertGreater(counts['detach']['frame_bytes'], 0)

    def tree_ops(self, name):
        ir = self.compile(TREE)
        generate = MemoryEmitter.generate
        ops = []

        def counted(emitter):
            code = generate(emitter)
            if emitter.fn.value == name:
                ops.extend(op for op, _, _ in decode(code))
            return code

        with tempfile.TemporaryDirectory() as temporary, patch.object(MemoryEmitter, 'generate', counted):
            build_direct(ir, temporary)
        return ops

    def test_push_address_survives_recursive_calls(self):
        # The push loads the slab data pointer. Both child stores reuse
        # its computed address, even after the recursive pushes.
        ops = self.tree_ops('build')
        self.assertEqual(ops.count(OP["i32.load"][0]), 1)
        # One wide store for the two empty children and one for the length.
        # Only the later child assignments need separate narrow stores.
        self.assertEqual(ops.count(OP["i64.store"][0]), 2)
        self.assertEqual(ops.count(OP["i32.store"][0]), 2)

    def test_by_value_match_loads_each_niche_scrutinee_once(self):
        # One load of the slab data pointer and one for each child. Reading a
        # payload in either match arm does not reload the scrutinee.
        self.assertEqual(self.tree_ops('check').count(OP["i32.load"][0]), 3)

    def test_reassigned_id_and_fresh_loop_bindings(self):
        self.compare('''import "base:mem"
error Error { include mem.Error, include mem.SlabError }
type Row { value: usize }

fn run() -> Error!usize {
    mut heap = system_allocator()
    mut rows = try slab_reserve(Row, mut heap, 4)
    mut selected = try slab_push(mut rows, Row { value: 100 })
    mut total: usize = 0
    for i in 1..4 {
        let fresh = try slab_push(mut rows, Row { value: i as usize })
        selected = fresh
        rows[selected].value += 10
        total += rows[fresh].value
    }
    return total + rows[selected].value
}
export extern "C" fn probe() -> usize { return run() catch 0 }
''', 11 + 12 + 13 + 13)

    def test_borrowed_niche_matches_agree_across_backends(self):
        source = TREE.replace('match node.left', 'match borrow node.left').replace(
            'match node.right', 'match borrow node.right')
        self.compare(source, EXPECTED)

    def test_match_arms_do_not_test_the_tag_twice(self):
        ir = self.compile(TREE)
        trap_if = memory.trap_if
        def traps(known=MemoryEmitter.tag_known):
            emitted = []
            def counted(condition, *report):
                emitted.append(condition)
                return trap_if(condition, *report)
            with tempfile.TemporaryDirectory() as temporary, patch.object(memory, 'trap_if', counted), \
                    patch.object(MemoryEmitter, 'tag_known', known):
                build_direct(ir, temporary)
                self.assertEqual(self.execute(Path(temporary), [('probe', []), ('full', [])]),
                                 [{'value': str(EXPECTED)}, {'value': '77'}])
            return len(emitted)
        # check and detach each bind two payloads in the last arm of a niche match.
        self.assertEqual(traps(lambda *args: False) - traps(), 4)


if __name__ == '__main__': unittest.main()

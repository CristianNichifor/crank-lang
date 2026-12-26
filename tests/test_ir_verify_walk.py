"""The IR verifier keeps its answers and its first failure without closure cycles, recursion or repeated type walks."""
import gc
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Ty, compile_source, expression_children
from crank_lang.ir import ir_verify
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError, addressable, verify_ir
from crank_lang.ir.pass_verify import verification
from tools.checks.conformance import checked

SCOPES = '''fn main() -> i32 {
    let outer: i32 = 1
    mut total: i32 = 0
    if outer == 1 {
        let inner: i32 = 2
        total = inner
    } else {
        let other: i32 = 3
        total = other
    }
    for step in outer..4 {
        total = total + step
    }
    let last: i32 = 5
    return total + last
}
'''

OWNERS = '''import "base:mem"
type Holder { bytes: Buffer(u8), count: i32 }
fn length(holder: ref Holder) -> usize { return holder.bytes.len }
fn bump(count: mut i32) { count += 1 }
fn run() -> mem.Error!usize {
    mut heap = system_allocator()
    mut holder = Holder { bytes: try buffer.reserve(u8, mut heap, 4), count: 0 }
    bump(mut holder.count)
    try buffer.push(mut holder.bytes, 1)
    return length(ref holder)
}
fn main() {}
'''

NATIVE = '''import "base:mem"
error Error { include mem.Error, include mem.PopError }
extern "C" allocator pool;
fn probe() -> Error!usize {
    unsafe {
        mut a = try native_allocator(pool)
        let b = try buffer.reserve(u8, mut a, 8)
        return buffer.capacity(b)
    }
}
fn main() {}
'''


def compiled(source):
    _, _, checker, diagnostics = compile_source(source)
    assert diagnostics == [], [d.message for d in diagnostics]
    return lower(checker)


def from_file(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'probe.crk'
        path.write_text(source)
        return checked(path)


def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(expression_children(node))
        yield from walk(node.attrs.get('body', ()))
        yield from walk(node.attrs.get('else', ()))


def find(nodes, kind, value=None):
    return next(n for n in walk(nodes) if n.kind == kind and (value is None or n.value == value))


def fault(ir):
    try:
        verify_ir(ir)
    except IRInvariantError as error:
        return error
    raise AssertionError('malformed IR was accepted')


class AllocationTests(unittest.TestCase):
    def garbage(self, ir):
        verify_ir(ir)  # imports and caches of the first call are not garbage of the second
        enabled = gc.isenabled()
        # Garbage of an earlier test can need two collections: an object whose dict holds itself and another
        # dict that holds the object, as in test_ast_copy, leaves both dicts to the second one.
        while gc.collect(): pass
        gc.disable()
        try:
            verify_ir(ir)
            return gc.collect()
        finally:
            if enabled:
                gc.enable()

    def test_a_verification_leaves_nothing_for_the_cycle_collector(self):
        for label, ir in (('scopes', compiled(SCOPES)), ('owners', from_file(OWNERS)), ('native', from_file(NATIVE))):
            with self.subTest(ir=label):
                self.assertEqual(self.garbage(ir), 0)
                with verification('native'):
                    self.assertEqual(self.garbage(ir), 0)

    def test_ownership_of_one_type_object_is_computed_once_per_verification(self):
        ir = from_file(OWNERS)
        seen = []
        original = ir_verify.owns

        def owns(ty, records):
            if ty.elem is not None or ty.name in records:
                seen.append(ty)
            return original(ty, records)
        with patch.object(ir_verify, 'owns', owns):
            verify_ir(ir)
            once = len(seen)
            self.assertGreater(once, 0)
            self.assertEqual(len({id(ty) for ty in seen}), once)
            verify_ir(ir)
        self.assertEqual(len(seen), 2 * once)  # nothing is kept for the next verification


class DepthTests(unittest.TestCase):
    def nested(self, ir, depth=4000):
        fn = ir.functions['main']
        token, body = fn.token, []
        innermost = body
        condition = find(fn.children, 'if').children[0]
        for _ in range(depth):
            inner = []
            body.append(Node('if', token, children=[condition], attrs={'body': inner}))
            body = inner
        fn.children.insert(2, innermost[0])
        return body

    def test_blocks_nest_deeper_than_the_host_call_stack(self):
        ir = compiled(SCOPES)
        body = self.nested(ir)
        for mode in (None, 'native'):
            with verification(mode):
                self.assertIs(verify_ir(ir), ir)
        # The innermost block is still checked, by the node walk and by the scope replay.
        use = find(ir.functions['main'].children[3:], 'name', 'inner')
        body.append(Node('discard', use.token, children=[use]))
        self.assertIs(verify_ir(ir), ir)
        with verification('native'):
            error = fault(ir)
        self.assertIs(error.node, use)
        self.assertIn('outside its lexical scope', error.diagnostic.message)

    def test_place_projections_nest_deeper_than_the_host_call_stack(self):
        ir = compiled(SCOPES)
        name = find(ir.functions['main'].children, 'name', 'outer')
        place = name
        for _ in range(4000):
            place = Node('member', name.token, 'field', [place], {'resolved': Ty('i32')})
        self.assertTrue(addressable(place))
        name.kind = 'literal'
        self.assertFalse(addressable(place))


class ScopeTests(unittest.TestCase):
    def rejected(self, change):
        ir = compiled(SCOPES)
        body = ir.functions['main'].children
        with verification('native'):
            verify_ir(ir)
            expected = change(body)
            error = fault(ir)
        self.assertIn('binding is outside its lexical scope or used before initialization', error.diagnostic.message)
        self.assertIs(error.node, expected)

    def test_a_binding_ends_with_its_block(self):
        def after_the_block(body):
            use = find(body, 'name', 'inner')
            body[-1].children[0].children[1] = use
            return use

        def body_binding_in_else(body):
            branch = find(body, 'if')
            use = find(branch.attrs['body'], 'name', 'inner')
            find(branch.attrs['else'], 'assign').children[1] = use
            return use

        def iterator_after_the_loop(body):
            use = find(body, 'name', 'step')
            body[-1].children[0].children[1] = use
            return use
        for change in (after_the_block, body_binding_in_else, iterator_after_the_loop):
            with self.subTest(change=change.__name__):
                self.rejected(change)

    def test_a_binding_starts_after_its_own_statement(self):
        def before_the_statement(body):
            use = find(body, 'name', 'last')
            find(find(body, 'if').attrs['body'], 'assign').children[1] = use
            return use

        def in_its_own_initializer(body):
            use = find(body, 'name', 'last')
            find(body, 'bind', 'last').children[0] = use
            return use
        self.rejected(before_the_statement)
        self.rejected(in_its_own_initializer)

    def test_a_slice_iterator_is_visible_in_its_body_only(self):
        source = '''fn main() -> i32 {
    let items = [2]i32 { 1, 2 }
    mut total: i32 = 0
    let part: []i32 = items
    for item in part { total = item }
    total = 3
    return total
}
'''
        for position in (1, 5):
            with self.subTest(position=position), verification('native'):
                ir = compiled(source)
                body = ir.functions['main'].children
                self.assertIs(verify_ir(ir), ir)
                use = find(find(body, 'for').attrs['body'], 'name', 'item')
                body[position].children[-1] = use
                error = fault(ir)
                self.assertIn('outside its lexical scope', error.diagnostic.message)
                self.assertIs(error.node, use)

    def test_the_first_scope_failure_in_source_order_is_reported(self):
        def both(body):
            branch = find(body, 'if')
            early, late = find(body, 'name', 'step'), find(body, 'name', 'inner')
            body[-1].children[0].children[1] = late
            find(branch.attrs['else'], 'assign').children[1] = early
            return early
        self.rejected(both)


class PrecedenceTests(unittest.TestCase):
    def test_a_declaration_in_the_body_fails_before_one_in_the_else_or_after(self):
        order = ['inner', 'other', 'last']
        for position, early in enumerate(order):
            for late in order[position + 1:]:
                with self.subTest(first=early, second=late):
                    ir = compiled(SCOPES)
                    body = ir.functions['main'].children
                    expected = find(body, 'bind', early)
                    for name in (late, early):
                        find(body, 'bind', name).attrs['resolved'] = Ty('u64')
                    error = fault(ir)
                    self.assertIn('declaration disagrees with binding metadata', error.diagnostic.message)
                    self.assertIs(error.node, expected)

    def test_a_native_failure_in_a_later_statement_still_comes_first(self):
        ir = compiled(SCOPES)
        body = ir.functions['main'].children
        del find(body, 'literal').attrs['resolved']
        find(body, 'bind', 'last').attrs['resolved'] = Ty('slice', Ty('NativeAllocator'))
        error = fault(ir)
        self.assertIn('native authority must be directly constructed', error.diagnostic.message)
        self.assertIs(error.node, find(body, 'bind', 'last'))


class AuthorityTests(unittest.TestCase):
    """The authority of a type is remembered only as 'no accepted type holds any'."""

    def test_authority_is_found_in_every_part_of_a_type(self):
        native = Ty('NativeAllocator')
        for ty in (native, Ty('slice', native), Ty('buffer', Ty('array', native, 2)), Ty('Ptr', args=(native,)),
                   Ty('fn', Ty('void'), None, (native,)), Ty('fn', native)):
            for earlier in (False, True):
                with self.subTest(ty=ty, earlier=earlier):
                    ir = compiled(SCOPES)
                    body = ir.functions['main'].children
                    bind = find(body, 'bind', 'last')
                    bind.attrs['resolved'] = ty
                    ir.binding_info[bind.attrs['binding']]['type'] = ty
                    if earlier:
                        # An expression of the same type object is accepted before the binding is met.
                        find(body, 'literal').attrs['resolved'] = ty
                    error = fault(ir)
                    self.assertIn('native authority must be directly constructed', error.diagnostic.message)
                    self.assertIs(error.node, bind)

    def test_a_program_with_authority_is_accepted_and_its_operand_still_checked(self):
        ir = from_file(NATIVE)
        self.assertIs(verify_ir(ir), ir)
        body = find(ir.functions['probe'].children, 'unsafe').attrs['body']
        use = find(body, 'name', 'a')
        body.append(Node('discard', use.token, children=[Node('name', use.token, 'a', attrs=dict(use.attrs))]))
        error = fault(ir)
        self.assertIn('native authority escaped a direct mutable argument', error.diagnostic.message)
        self.assertIs(error.node, body[-1].children[0])

    def test_malformed_type_parts_are_met_where_a_binding_asks_for_them(self):
        broken = Ty('i32', args=None)
        ir = compiled(SCOPES)
        find(ir.functions['main'].children, 'literal').attrs['resolved'] = broken
        self.assertIs(verify_ir(ir), ir)
        ir.functions['main'].attrs['return'] = broken
        with self.assertRaises(TypeError):
            verify_ir(ir)


class OperandTests(unittest.TestCase):
    def test_borrowed_operands_need_storage_of_the_declared_type(self):
        def computed(call):
            call.children[1].children[0] = Node('literal', call.token, 1, attrs={'resolved': Ty('i32')})
            return call.children[1]

        def retyped(call):
            call.children[1].children[0].attrs['resolved'] = Ty('i64')
            return call.children[1]
        for change, message in ((computed, 'mutable operand has no addressable storage'),
                                (retyped, 'borrowed operand storage type disagrees with parameter')):
            with self.subTest(change=change.__name__):
                ir = from_file(OWNERS)
                call = next(n for n in walk(ir.functions['run'].children)
                            if n.kind == 'call' and n.children[0].value == 'bump')
                expected = change(call)
                error = fault(ir)
                self.assertIn(message, error.diagnostic.message)
                self.assertIs(error.node, expected)

    def test_an_owning_readonly_operand_needs_storage(self):
        ir = from_file(OWNERS)
        call = next(n for n in walk(ir.functions['run'].children)
                    if n.kind == 'call' and n.children[0].value == 'length')
        operand = call.children[1]
        call.children[1] = Node('record', call.token, children=[], attrs={'resolved': operand.attrs['resolved'], 'fields': {}})
        error = fault(ir)
        self.assertIn('owning readonly operand has no addressable storage', error.diagnostic.message)
        self.assertIs(error.node, call.children[1])


if __name__ == '__main__':
    unittest.main()

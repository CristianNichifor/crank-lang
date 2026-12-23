"""CBackend verifies an IR object it is handed in full each time: nothing is kept from an earlier verification."""
import unittest
from dataclasses import dataclass
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Ty, compile_source, expression_children
from crank_lang.ir import ir_verify
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError, verify_ir

PROGRAM = '''type Point { x: i32, y: i32 }
fn sum(point: ref Point, scale: i32) -> i32 {
    let base = point.x + point.y
    mut total = base
    if scale > 1 {
        total = total * scale
    } else {
        total = total + 1
    }
    return total
}
fn main() -> i32 {
    let point = Point { x: 1, y: 2 }
    return sum(ref point, 3)
}
'''

ALLOCATING = '''import "base:mem"
fn fill(space: mut Allocator, n: usize) -> mem.Error!usize {
    mut out = try buffer.reserve(u8, mut space, n)
    try buffer.push(mut out, 1)
    return out.len
}
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let used = try fill(mut heap, 4)
    assert(used == 1)
}
'''


def compiled(source=PROGRAM):
    _, _, checker, diagnostics = compile_source(source)
    assert diagnostics == [], [d.message for d in diagnostics]
    return lower(checker)


def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(expression_children(node))
        yield from walk(node.attrs.get('body', ()))
        yield from walk(node.attrs.get('else', ()))


def names(ir, function, value):
    return [n for n in walk(ir.functions[function].children) if n.kind == 'name' and n.value == value]


def failure(action, ir):
    try:
        action(ir)
    except IRInvariantError as error:
        return error
    raise AssertionError('malformed IR was accepted')


class BackendBoundaryTests(unittest.TestCase):
    def test_malformed_leaf_is_not_treated_as_an_empty_operand_list(self):
        for field, value in (("children", None), ("children", 0), ("children", set()), ("kind", [])):
            with self.subTest(field=field, value=value):
                ir = compiled()
                leaf = names(ir, 'sum', 'total')[-1]
                setattr(leaf, field, value)
                with self.assertRaises(TypeError):
                    verify_ir(ir)

    def test_backend_verifies_a_supplied_ir_object_every_time(self):
        ir = compiled()
        with patch.object(ir_verify, 'verify_ir', wraps=verify_ir) as checked:
            CBackend(ir, profile='hosted')
            CBackend(ir, profile='hosted')
        self.assertEqual([call.args[0] for call in checked.call_args_list], [ir, ir])

    def test_backend_rejects_ir_changed_after_lowering_and_after_an_accepted_backend(self):
        ir = compiled()
        CBackend(ir, profile='hosted')  # accepted once: nothing from it may vouch for the next
        use = names(ir, 'sum', 'total')[-1]
        use.attrs['resolved'] = Ty('u64')
        error = failure(lambda ir: CBackend(ir, profile='hosted'), ir)
        self.assertIn('reference disagrees with binding metadata', error.diagnostic.message)
        self.assertIs(error.node, use)

    def test_emitted_c_is_the_same_before_and_after_a_repeated_verification(self):
        first, _ = CBackend(compiled(), profile='hosted').generate()
        ir = compiled()
        for _ in range(3):
            verify_ir(ir)
        second, _ = CBackend(ir, profile='hosted').generate()
        self.assertEqual(first, second)


class RepeatedVerificationTests(unittest.TestCase):
    """Each case passes verification, changes the IR, and must fail the next one."""

    def mutated(self, change, source=PROGRAM):
        ir = compiled(source)
        self.assertIs(verify_ir(ir), ir)
        expected = change(ir)
        error = failure(verify_ir, ir)
        if expected is not None:
            self.assertIs(error.node, expected)
        return error.diagnostic.message

    def test_native_authority_in_an_equal_but_distinct_type_object(self):
        def change(ir):
            use = names(ir, 'sum', 'base')[0]
            use.attrs['resolved'] = Ty('NativeAllocator')
            return use
        self.assertIn('native authority escaped a direct mutable argument', self.mutated(change))

    def test_reference_type_changed_on_the_node(self):
        def change(ir):
            use = names(ir, 'sum', 'scale')[0]
            use.attrs['resolved'] = Ty('i64')
            return use
        self.assertIn('reference disagrees with binding metadata', self.mutated(change))

    def test_reference_type_changed_in_the_binding_metadata(self):
        def change(ir):
            use = names(ir, 'sum', 'scale')[0]
            info = ir.binding_info[use.attrs['binding']]
            self.assertIs(type(info['type']), Ty)
            info['type'] = Ty('i64')
        self.assertIn('declaration disagrees with binding metadata', self.mutated(change))

    def test_reference_renamed(self):
        def change(ir):
            use = names(ir, 'sum', 'scale')[0]
            use.value = 'total'
            return use
        self.assertIn('reference disagrees with binding metadata', self.mutated(change))

    def test_type_accepted_earlier_is_checked_against_the_current_records(self):
        def change(ir):
            del ir.records['Point']
        self.assertIn('unknown concrete type Point', self.mutated(change))

    def test_resolved_type_removed_or_replaced_by_a_non_type(self):
        def removed(ir):
            use = names(ir, 'sum', 'scale')[0]
            del use.attrs['resolved']
            return use
        self.assertIn('value has no resolved type', self.mutated(removed))

        def replaced(ir):
            use = names(ir, 'sum', 'scale')[0]
            use.attrs['resolved'] = 'i32'
            return use
        self.assertIn('missing concrete runtime type', self.mutated(replaced))

    def test_unlowered_type_on_a_leaf(self):
        def change(ir):
            literal = next(n for n in walk(ir.functions['main'].children) if n.kind == 'literal')
            literal.attrs['resolved'] = Ty('Pair', args=(Ty('i32'),))
            return literal
        self.assertIn('unlowered compile-time type', self.mutated(change))

    def test_local_allocator_without_an_owner(self):
        def change(ir):
            bind = next(n for n in walk(ir.functions['sum'].children) if n.kind == 'bind' and n.value == 'base')
            bind.attrs['resolved'] = Ty('Allocator')
            return bind
        self.assertIn('a local allocator has no owner', self.mutated(change))

    def test_mutable_operand_mode_changed_on_a_call(self):
        def change(ir):
            call = next(n for n in walk(ir.functions['main'].children)
                        if n.kind == 'call' and n.children[0].value == 'fill')
            operand = call.children[1]
            self.assertEqual((operand.kind, operand.value), ('prefix', 'mut'))
            call.children[1] = operand.children[0]
            return call.children[1]
        self.assertIn('resolved call mutable operand mismatch', self.mutated(change, ALLOCATING))

    def test_write_and_mutable_borrow_checks_follow_the_node_kind(self):
        ir = compiled(ALLOCATING)
        kinds = {n.kind for fn in ir.functions.values() for n in walk(fn.children)}
        self.assertLessEqual({'bind', 'call', 'prefix', 'name', 'literal'}, kinds)
        self.assertIs(verify_ir(ir), ir)
        self.assertIs(verify_ir(ir), ir)


class TypeEqualityTests(unittest.TestCase):
    def test_an_equal_type_in_a_distinct_object_is_still_accepted(self):
        ir = compiled()
        for use in names(ir, 'sum', 'scale'):
            original = use.attrs['resolved']
            use.attrs['resolved'] = Ty(original.name, original.elem, original.size, original.args)
            self.assertIsNot(use.attrs['resolved'], original)
        self.assertIs(verify_ir(ir), ir)

    def test_a_type_subclass_is_compared_in_full_and_never_taken_for_the_plain_type(self):
        @dataclass(frozen=True)
        class Other(Ty):
            pass

        for name, message in (('i32', 'reference disagrees with binding metadata'),
                              ('NativeAllocator', 'reference disagrees with binding metadata')):
            with self.subTest(name=name):
                ir = compiled()
                use = names(ir, 'sum', 'scale')[0]
                use.attrs['resolved'] = Other(name)
                ir.binding_info[use.attrs['binding']]['type'] = Ty('i32')
                error = failure(verify_ir, ir)
                self.assertIn(message, error.diagnostic.message)
                self.assertIs(error.node, use)

    def test_one_subclass_object_shared_with_the_metadata_is_still_compared(self):
        compared = []

        @dataclass(frozen=True, eq=False)
        class Recorded(Ty):
            def __eq__(self, other):
                compared.append(other)
                return other is self
            __hash__ = Ty.__hash__

        ir = compiled()
        shared = Recorded('i32')
        uses = names(ir, 'sum', 'total')
        bind = next(n for n in walk(ir.functions['sum'].children) if n.kind == 'bind' and n.value == 'total')
        for node in (bind, *uses):
            node.attrs['resolved'] = shared
        ir.binding_info[bind.attrs['binding']]['type'] = shared
        self.assertGreater(len(uses), 2)
        self.assertIs(verify_ir(ir), ir)
        # Its declaration and every reference ask the type itself; identity alone is not trusted.
        self.assertEqual(sum(other is shared for other in compared), 1 + len(uses))

    def test_module_constants_are_the_types_they_name(self):
        self.assertEqual(ir_verify._NATIVE_ALLOCATOR, Ty('NativeAllocator'))
        self.assertEqual(ir_verify._ALLOCATOR, Ty('Allocator'))
        with self.assertRaises(Exception):
            ir_verify._NATIVE_ALLOCATOR.name = 'i32'


if __name__ == '__main__':
    unittest.main()

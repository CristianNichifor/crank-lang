"""The IR verifier walks each function once with its lexical context in locals: same checks, same first failure."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, compile_source, expression_children
from crank_lang.ir import ir_verify
from crank_lang.ir.pass_verify import verification
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError, verify_ir
from tools.checks.conformance import checked

FOREIGN = '''extern "C" fn c_value(x: i32) -> i32;
fn main() -> i32 {
    mut total = 0
    unsafe {
        if total == 0 {
            total = c_value(1)
        } else {
            total = c_value(2)
        }
    }
    return total
}
'''

CONTEXT = '''context C { n: mut i32 }
fn use() -> i32 using C { return context.n }
fn main() -> i32 {
    mut total = 0
    with C = C { n: 1 } { total = use() }
    return total
}
'''

BRANCHES = '''fn pick(flag: bool) -> i32 {
    mut total = 0
    if flag == true {
        total = 10
    } else {
        total = 20
    }
    total = 30
    return total
}
fn main() -> i32 { return pick(true) }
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


def walk(nodes):
    """Preorder in the verifier's order: a node, its operands, its body, its else."""
    for node in nodes:
        yield node
        yield from walk(expression_children(node))
        yield from walk(node.attrs.get('body', ()))
        yield from walk(node.attrs.get('else', ()))


def first(nodes, kind, **where):
    return next(n for n in walk(nodes) if n.kind == kind and all(getattr(n, k) == v for k, v in where.items()))


def failure(ir):
    try:
        verify_ir(ir)
    except IRInvariantError as error:
        return error
    raise AssertionError('malformed IR was accepted')


class LexicalContextTests(unittest.TestCase):
    def test_unsafe_depth_covers_nested_blocks_and_ends_with_the_body(self):
        ir = compiled(FOREIGN)
        verify_ir(ir)
        body = ir.functions['main'].children
        unsafe = first(body, 'unsafe')
        branch = first(unsafe.attrs['body'], 'if')
        # The same statement after the unsafe block is outside it; the body's call is met before the else's.
        position = next(i for i, n in enumerate(body) if n is unsafe)
        unsafe.attrs['body'] = [n for n in unsafe.attrs['body'] if n is not branch]
        body.insert(position + 1, branch)
        error = failure(ir)
        self.assertIn('foreign call outside lexical unsafe scope', error.diagnostic.message)
        self.assertIs(error.node, first(branch.attrs['body'], 'call'))
        self.assertEqual(error.diagnostic.token.line, 6)

    def test_unsafe_depth_survives_an_inner_scope(self):
        ir = compiled(FOREIGN)
        unsafe = first(ir.functions['main'].children, 'unsafe')
        token = unsafe.token
        # Inner scoped statements end before the foreign calls: the outer depth must be back.
        unsafe.attrs['body'][:0] = [Node('unsafe', token, attrs={'body': []}), Node('defer', token, attrs={'body': []}),
                                    Node('with', token, 'Missing', attrs={'body': []})]
        verify_ir(ir)

    def test_with_capability_is_active_only_in_its_body(self):
        ir = compiled(CONTEXT)
        verify_ir(ir)
        read = ir.functions['use'].children[0]
        self.assertEqual(first([read], 'name', value='context').attrs['resolved'].name, 'C')
        body = ir.functions['main'].children
        scope = first(body, 'with')
        scope.attrs['body'].append(read)
        verify_ir(ir)
        scope.attrs['body'].pop()
        for position in (0, next(i for i, n in enumerate(body) if n is scope) + 1):
            with self.subTest(position=position):
                body.insert(position, read)
                error = failure(ir)
                self.assertIn('implicit context disagrees with active capability storage', error.diagnostic.message)
                self.assertIs(error.node, first([read], 'name', value='context'))
                body.pop(position)
        verify_ir(ir)

    def test_defer_marks_its_whole_subtree_and_nothing_after_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'probe.crk'
            path.write_text(NATIVE)
            ir = checked(path)
        verify_ir(ir)
        body = first(ir.functions['probe'].children, 'unsafe').attrs['body']
        reserve = next(n for n in body if n.kind == 'bind' and n.value == 'b')
        position = next(i for i, n in enumerate(body) if n is reserve)
        token = reserve.token
        ended = Node('defer', token, attrs={'body': [Node('unsafe', token, attrs={'body': []})]})
        body.insert(position, ended)
        verify_ir(ir)  # a defer that ended earlier does not reach the next statement
        body.remove(ended)
        for inner in ([reserve], [Node('unsafe', token, attrs={'body': []}), reserve],
                      [Node('if', token, attrs={'body': [], 'else': [reserve]})]):
            with self.subTest(inner=[n.kind for n in inner]):
                body[position] = Node('defer', token, attrs={'body': inner})
                error = failure(ir)
                self.assertIn('deferred native authority', error.diagnostic.message)
                body[position] = reserve
        verify_ir(ir)


class WalkOrderTests(unittest.TestCase):
    def test_first_failure_follows_operands_body_else_then_the_next_statement(self):
        lines = {'condition': 3, 'body': 4, 'else': 6, 'next': 8}

        def literal(ir, line):
            return next(n for n in walk(ir.functions['pick'].children) if n.kind == 'literal' and n.token.line == line)
        order = list(lines)
        for early in range(len(order)):
            for late in range(early + 1, len(order)):
                with self.subTest(first=order[early], second=order[late]):
                    ir = compiled(BRANCHES)
                    del literal(ir, lines[order[late]]).attrs['resolved']
                    expected = literal(ir, lines[order[early]])
                    del expected.attrs['resolved']
                    error = failure(ir)
                    self.assertIn('value has no resolved type', error.diagnostic.message)
                    self.assertIs(error.node, expected)
                    self.assertEqual(error.diagnostic.token.line, lines[order[early]])

    def test_native_failure_still_precedes_an_earlier_node_failure(self):
        from crank_lang.frontend.frontend import Ty
        ir = compiled(BRANCHES)
        body = ir.functions['pick'].children
        del first(body, 'literal').attrs['resolved']
        first(body, 'bind').attrs['resolved'] = Ty('u64')
        self.assertIn('declaration disagrees with binding metadata', failure(ir).diagnostic.message)
        first(body, 'bind').attrs['resolved'] = Ty('NativeAllocator')
        self.assertIn('native authority must be directly constructed', failure(ir).diagnostic.message)

    def test_a_tuple_in_a_block_is_malformed_ir_not_a_context_entry(self):
        for stray in ((True, None, 0), (), (False, 'C', 1)):
            with self.subTest(stray=stray):
                ir = compiled(BRANCHES)
                ir.functions['pick'].children.insert(1, stray)
                with self.assertRaises(AttributeError):
                    verify_ir(ir)


class WorkTests(unittest.TestCase):
    def counted(self, source):
        ir = compiled(source)
        seen = {'parts': [], 'operands': []}
        parts, operands = ir.call_parts, ir_verify.operands

        def call_parts(node):
            seen['parts'].append(node)
            return parts(node)

        def counting_operands(node, parts=None):
            seen['operands'].append(node)
            return operands(node, parts)
        ir.call_parts = call_parts
        with patch.object(ir_verify, 'operands', counting_operands):
            verify_ir(ir)
        del ir.call_parts
        return ir, seen

    def test_each_node_is_walked_once_and_each_call_is_split_once(self):
        for source in (FOREIGN, CONTEXT, BRANCHES):
            with self.subTest(source=source.splitlines()[0]):
                ir, seen = self.counted(source)
                nodes = [n for fn in ir.functions.values() for n in walk(fn.children)]
                self.assertGreater(len(nodes), 10)
                self.assertEqual([id(n) for n in seen['operands']], [id(n) for n in nodes])
                calls = [n for n in nodes if n.kind == 'call']
                self.assertTrue(calls)
                self.assertEqual([id(n) for n in seen['parts']], [id(n) for n in calls])

    def test_readonly_slice_parameter_and_loop_skip_ownership_searches(self):
        ir = compiled('fn visit(values: []Buffer(u8)) { for item in values {} }')
        fn = ir.functions['visit']
        param, = fn.attrs['params']
        view = param.attrs['type']
        with verification(None), patch.object(ir_verify, 'owns', wraps=ir_verify.owns) as owns:
            verify_ir(ir)
            owns.assert_not_called()
            param.attrs['mutable'] = True
            error = failure(ir)
            self.assertIs(error.node, param)
            self.assertIn('mutable view of owning elements', error.diagnostic.message)
            owns.assert_called_once_with(view.elem, ir.records)
            param.attrs['mutable'] = False
            loop = first(fn.children, 'for')
            loop.attrs['mutable'] = True
            error = failure(ir)
            self.assertIs(error.node, loop)
            self.assertIn('mutable iteration over owning slice', error.diagnostic.message)

    def test_ordinary_call_children_are_sliced_only_once(self):
        class Tracked(list):
            def __getitem__(self, index):
                if isinstance(index, slice):
                    slices.append(index)
                return super().__getitem__(index)

        for source in (FOREIGN, CONTEXT, BRANCHES):
            with self.subTest(source=source.splitlines()[0]):
                ir = compiled(source)
                calls = [node for fn in ir.functions.values() for node in walk(fn.children) if node.kind == 'call']
                self.assertTrue(calls)
                slices = []
                for call in calls:
                    call.children = Tracked(call.children)
                with verification(None):
                    verify_ir(ir)
                self.assertEqual(slices, [slice(1, None)] * len(calls))

    def test_reused_call_operands_match_the_frontend_and_preserve_arguments(self):
        ir = compiled(BRANCHES)
        call = first(ir.functions['main'].children, 'call')
        head, arg = call.children
        call.children.extend([head, arg])
        for name in (*ir_verify.TYPE_OPERAND_POSITIONS, 'native_allocator', 'pick'):
            for indirect in (True, False):
                with self.subTest(name=name, indirect=indirect):
                    head.value = name
                    call.attrs = {'fields': {'a': head, 'b': arg}}
                    if indirect:
                        call.attrs['indirect'] = True
                    parts = ir.call_parts(call)
                    actual = ir_verify.operands(call, parts)
                    self.assertEqual(list(map(id, actual)), list(map(id, expression_children(call))))
                    self.assertEqual(parts[1], call.children[1:])

    def test_operands_of_a_call_exclude_the_callee_and_include_record_fields(self):
        ir = compiled(CONTEXT)
        call = first(ir.functions['main'].children, 'call')
        self.assertEqual(list(ir_verify.operands(call)), list(call.children[1:]))
        self.assertIsNot(ir_verify.operands(call), call.children)
        record = first(ir.functions['main'].children, 'record')
        self.assertEqual(list(ir_verify.operands(record)), [*record.children, *record.attrs['fields'].values()])


if __name__ == '__main__':
    unittest.main()

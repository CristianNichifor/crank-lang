"""The effect scan walks each function once, hands out only the nodes a rule reads and reports as before."""
import json
from pathlib import Path
import tempfile
import unittest

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Node, expression_children
from crank_lang.semantics import function_effects
from crank_lang.semantics.function_effects import _INERT_NODES, _KNOWN_NODES, _reached_origins, compute_function_effects


class _Token:
    file = 'test'

    def __init__(self, line, col=1):
        self.line, self.col = line, col


class _FakeIR:
    records = {}
    native_providers = {}
    foreign_functions = {}

    def __init__(self, functions):
        self.functions = functions

    def call_parts(self, node):
        return node.children[0].value, node.children[1:]


def _every_node(function):
    """The walk as it was before inert nodes were skipped: every node, with expression_children asked of each."""
    pending = list(reversed(function.children))
    seen = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, Node):
            yield None
            continue
        if id(node) in seen:
            continue
        seen.add(id(node))
        yield node
        nested = [*expression_children(node)]
        for key in ('body', 'else', 'arms'):
            nested.extend(node.attrs.get(key, ()))
        pending.extend(reversed(nested))


def _with(name, replacement, run):
    original = getattr(function_effects, name)
    setattr(function_effects, name, replacement)
    try:
        return run()
    finally:
        setattr(function_effects, name, original)


def _report(ir, **options):
    return json.dumps(compute_function_effects(ir, **options))


def _odd_functions():
    """Shapes the lowered applications do not have: a value that is no node, a node held twice,
    an unknown kind with a body, inert kinds that hold effects, and fields beside children."""
    at = _Token
    shared = Node('binary', at(2, 3), '+', children=[Node('name', at(2, 1), 'a'), Node('literal', at(2, 5), 1)])
    record = Node('record', at(3, 1), 'R', children=[Node('index', at(3, 2), children=[Node('name', at(3, 3), 'xs')])],
                  attrs={'fields': {'x': Node('deref', at(3, 9), children=[Node('name', at(3, 10), 'p')]),
                                    'y': Node('call', at(3, 20), children=[Node('name', at(3, 20), 'print')])}})
    future = Node('future_statement', at(4, 1), children=[Node('literal', at(4, 2), 0)],
                  attrs={'body': [Node('call', at(5, 1), children=[Node('name', at(5, 1), 'leaf')])],
                         'else': [Node('while', at(6, 1), children=[Node('literal', at(6, 7), True)], attrs={'body': []})],
                         'arms': [Node('assign', at(7, 1), children=[Node('name', at(7, 1), 'a'), shared])]})
    inert = Node('if', at(8, 1), children=[Node('member', at(8, 4), 'f', children=[shared])],
                 attrs={'body': [Node('return', at(9, 1), children=[record])],
                        'else': [Node('expr', at(10, 1), children=[Node('cast', at(10, 2), children=[Node('name', at(10, 3), 'a')])])]})
    typed = Node('call', at(11, 1), children=[Node('name', at(11, 1), 'future_builtin'), Node('slice', at(11, 9))],
                 attrs={'fields': {'z': Node('enum_take', at(11, 30))}})
    return {
        'odd': Node('fn', at(1), 'odd', children=[shared, 'not a node', future, inert, None, typed, shared],
                    attrs={'params': []}),
        'leaf': Node('fn', at(20), 'leaf', children=[Node('call', at(20, 5), children=[Node('name', at(20, 5), 'odd')])],
                     attrs={'params': []}),
        'still': Node('fn', at(30), 'still', children=[Node('return', at(30, 1), children=[Node('literal', at(30, 8), 1)])],
                      attrs={'params': []}),
    }


class EffectWalkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'program.crk'
            path.write_text(SOURCE)
            cls.lowered = checked(path)
        cls.odd = _FakeIR(_odd_functions())

    def programs(self):
        return (self.lowered, self.odd)

    def test_inert_kinds_are_known_and_read_by_no_rule(self):
        self.assertLess(_INERT_NODES, _KNOWN_NODES)
        self.assertLessEqual({'name', 'literal', 'member', 'return', 'if', 'expr'}, _INERT_NODES)
        self.assertFalse(_INERT_NODES & {'call', 'bind', 'assign', 'drop', 'while', 'for', 'binary', 'index'})

    def test_walk_hands_out_the_read_nodes_of_the_full_walk_in_its_order(self):
        kinds = set()
        for ir in self.programs():
            for function in ir.functions.values():
                expected = [node for node in _every_node(function) if node is None or node.kind not in _INERT_NODES]
                found = list(function_effects._walk(function))
                self.assertEqual([id(node) for node in found], [id(node) for node in expected], function.value)
                kinds.update(node.kind for node in _every_node(function) if node is not None)
        # The fixtures reach operands through each route: a call, record fields, blocks and inert parents.
        self.assertLessEqual({'call', 'record', 'if', 'while', 'for', 'member', 'future_statement'}, kinds)
        odd = list(function_effects._walk(self.odd.functions['odd']))
        self.assertEqual(odd.count(None), 2)
        self.assertEqual(len([node for node in odd if node is not None and node.kind == 'binary']), 1)

    def test_reports_match_the_full_walk(self):
        for ir in self.programs():
            roots = set(sorted(ir.functions)[::2])
            for options in ({}, {'origins': False}, {'roots': roots}):
                expected = _with('_walk', _every_node, lambda: _report(ir, **options))
                self.assertEqual(_report(ir, **options), expected, options)
            flags = tuple(flag for flag in function_effects._FLAGS if flag != 'may_diverge')
            expected = _with('_walk', _every_node, lambda: _reached_origins(ir, roots, flags))
            self.assertEqual(json.dumps(_reached_origins(ir, roots, flags)), json.dumps(expected))

    def test_odd_shapes_keep_their_witnesses(self):
        odd = compute_function_effects(self.odd)['odd']
        self.assertTrue(all(odd[flag] for flag in function_effects._FLAGS))
        self.assertEqual(odd['origins']['may_unknown']['operation'], 'unknown-node-value')
        # The first operation in source order is the witness, ahead of the value that is no node.
        self.assertEqual((odd['origins']['may_trap']['operation'], odd['origins']['may_trap']['line'],
                          odd['origins']['may_trap']['column']), ('operation-may-trap:binary', 2, 3))
        for reason in ('unknown-node:future_statement', 'operation-may-trap:binary', 'operation-may-trap:index',
                       'operation-may-trap:deref', 'operation-may-trap:cast', 'operation-may-trap:enum_take',
                       'io:print', 'loop-may-diverge', 'write-or-mutable-place', 'unknown-intrinsic:future_builtin',
                       'recursive-call-cycle', 'callee:leaf'):
            self.assertIn(reason, odd['reasons'])
        # Every argument of a builtin without a type operand is read, also beside fields.
        self.assertIn('operation-may-trap:slice', odd['reasons'])
        still = compute_function_effects(self.odd)['still']
        self.assertEqual((still['reasons'], still['origins']), ([], {}))

    def test_operands_are_asked_of_calls_and_records_only(self):
        for ir in self.programs():
            asked = []

            def record(node):
                asked.append(node)
                return expression_children(node)

            _with('expression_children', record, lambda: compute_function_effects(ir))
            # Functions are scanned in the order of their names.
            nodes = [node for _, function in sorted(ir.functions.items())
                     for node in _every_node(function) if node is not None]
            expected = [node for node in nodes if node.kind == 'call' or 'fields' in node.attrs]
            self.assertEqual([id(node) for node in asked], [id(node) for node in expected])
            self.assertLess(len(asked), len(nodes) // 2)


SOURCE = '''
import "base:cleanup"
import "base:mem"
type Noisy {id:i32}
impl cleanup.Cleanup for Noisy {fn cleanup(self:mut Self) {report(self.id)}}
fn report(id:i32) {print(id)}
type Point {x:i32, y:i32}
type Pair(comptime T: Type) {left:T, right:T}
fn holds()->i32 {let noisy = Noisy {id:1} return noisy.id}
fn total(items:[]i32)->i32 {mut sum = 0 for x in items {sum += x} return sum}
fn bump(point:mut Point, by:i32) {point.x += by}
fn climb(n:i32)->i32 {mut i = 0 while i < n {if i % 2 == 0 {i += 2} else {i += 1}} return i}
fn swapped(comptime T: Type, pair:Pair(T))->Pair(T) {return Pair(T) {left:pair.right, right:pair.left}}
fn grown()->mem.Error!i32 {
    mut heap = system_allocator()
    mut bytes = try buffer.reserve(u8, mut heap, 4)
    return bytes.len as i32
}
fn pure_rec(n:i32)->i32 {if n>0 {return pure_rec(n-1)} return 0}
fn main() {
    mut point = Point {x:1, y:2}
    bump(mut point, holds())
    let table = [3]i32 {1, 2, 3}
    let pair = swapped(Pair(i32) {left:point.x, right:total(table)})
    print(pair.left + climb(4) + pure_rec(2) + (grown() catch 0))
}
'''


if __name__ == '__main__':
    unittest.main()

"""The fused node walk keeps checked dependency summaries unchanged."""
import unittest
from unittest.mock import patch

from crank_lang.incremental import checked_dependencies as dependencies
from crank_lang.frontend.frontend import Node, Ty


def _call(callee, **attrs):
    return Node('call', None, None, [], dict(attrs, callee=callee))


def _reference_nodes(value):
    """The node walk used before types were collected in the same pass."""
    pending = [value]
    seen = set()
    while pending:
        item = pending.pop()
        if type(item) is Node:
            if id(item) in seen:
                continue
            seen.add(id(item))
            yield item
            pending.extend(reversed(item.children))
            pending.extend(reversed(tuple(item.attrs.values())))
        elif type(item) in (tuple, list):
            pending.extend(reversed(item))
        elif type(item) is dict:
            pending.extend(reversed(tuple(item.values())))


def _reference_type_names(function):
    return {ty.name for ty in dependencies._iter_types(function)}


class _IR:
    def __init__(self, functions):
        self.functions = functions
        self.foreign_functions = {}


class CheckedDependencyWalkTests(unittest.TestCase):
    def assert_matches_reference(self, function):
        nodes, names = dependencies._walk_function(function)
        expected = tuple(_reference_nodes(function))
        self.assertEqual(len(nodes), len(expected))
        self.assertTrue(all(left is right for left, right in zip(nodes, expected)))
        self.assertEqual(names, _reference_type_names(function))

    def test_calls_and_facts_share_one_walk_with_sorted_attributes(self):
        leaf = _call('leaf', live_after=[], readonly=True, mutable=False)
        shared = Node('expr', None, None, [leaf], {})
        body = Node('block', None, None, [shared, shared, _call('missing')], {})
        function = Node('fn', None, 'main', [body], {})
        ir = _IR({'leaf': Node('fn', None, 'leaf', [], {})})
        with patch.object(dependencies, '_walk_function',
                          wraps=dependencies._walk_function) as walk:
            nodes, _ = dependencies._walk_function(function)
        self.assertEqual(walk.call_count, 1)
        fallback = set()
        calls = dependencies._function_calls(nodes, ir, fallback)
        facts = dependencies._checked_facts(function, nodes, {}, (), fallback)
        self.assertEqual(calls, (('function', 'leaf'),))
        self.assertEqual(fallback, {'unresolved call target: missing'})
        # Attribute order follows the sorted checked-attribute vocabulary,
        # independent of dict insertion order; nodes without facts are omitted.
        self.assertEqual(facts, (('node', 'call', (
            ('live_after', ()), ('mutable', False), ('readonly', True))),))
        self.assertEqual(dependencies._SORTED_CHECKED_NODE_ATTRS,
                         tuple(sorted(dependencies._CHECKED_NODE_ATTRS)))

    def test_type_names_match_reference_through_every_container_shape(self):
        nested = Ty('Outer', Ty('Elem'), None, (Ty('Arg', None, None, (Ty('Deep'),)),))
        set_only = Node('expr', None, None, [], {'type': Ty('SetOnly')})
        child = Node('expr', None, None, [Node('leaf', None, None, [], {'type': Ty('Child')})], {})
        shared = Node('expr', None, None, [], {'type': nested, 'other': 3})
        body = Node('block', None, None, [shared, shared], {
            'listed': [Ty('Listed'), (Ty('Tupled'), 'text'), {'value': Ty('DictValue')}],
            'keys': {Ty('DictKey'): 1, 'plain': set_only},
            'set': frozenset({Ty('Frozen')}),
            'mixed': {(Ty('SetTuple'),), 'x'},
            'nested': [{'node': child}],
            'scalar': 7,
        })
        function = Node('fn', None, 'main', [body], {'ret': Ty('Ret'), 'missing': None})
        self.assert_matches_reference(function)
        _, names = dependencies._walk_function(function)
        self.assertTrue({'Deep', 'SetOnly', 'Child', 'DictKey', 'Frozen', 'SetTuple'} <= names)

    def test_compiled_programs_match_reference_walks(self):
        from pathlib import Path
        from crank_lang.ir.ir import lower
        from crank_lang.frontend.modules import ModuleLoader
        root = Path(__file__).resolve().parents[1]
        for name in ('record-buffer.crk', 'storage-collections.crk', 'views.crk'):
            with self.subTest(name=name):
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(
                    root / 'examples' / name)
                self.assertEqual(diagnostics, [])
                ir = lower(checker, stable_bindings=True)
                for function in ir.functions.values():
                    self.assert_matches_reference(function)


if __name__ == '__main__':
    unittest.main()

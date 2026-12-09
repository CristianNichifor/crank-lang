"""The fused node walk keeps checked dependency summaries unchanged."""
import unittest
from unittest.mock import patch

import checked_dependencies as dependencies
from frontend import Node


def _call(callee, **attrs):
    return Node('call', None, None, [], dict(attrs, callee=callee))


class _IR:
    def __init__(self, functions):
        self.functions = functions
        self.foreign_functions = {}


class CheckedDependencyWalkTests(unittest.TestCase):
    def test_calls_and_facts_share_one_walk_with_sorted_attributes(self):
        leaf = _call('leaf', live_after=[], readonly=True, mutable=False)
        shared = Node('expr', None, None, [leaf], {})
        body = Node('block', None, None, [shared, shared, _call('missing')], {})
        function = Node('fn', None, 'main', [body], {})
        ir = _IR({'leaf': Node('fn', None, 'leaf', [], {})})
        with patch.object(dependencies, '_walk_nodes', wraps=dependencies._walk_nodes) as walk:
            nodes = tuple(dependencies._walk_nodes(function))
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


if __name__ == '__main__':
    unittest.main()

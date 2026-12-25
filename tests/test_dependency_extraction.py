"""Checked dependency extraction does less work for the same summaries.

Liveness lists are the bulk of the checked node facts. The walk no longer
queues a list that holds only scalars, and a list of binding numbers is
converted once per distinct content. Both must leave nodes, type names, facts
and fallback reasons exactly as the general paths produce them, since summary
equality decides function reuse.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Ty
from crank_lang.incremental import checked_dependencies as dependencies
from crank_lang.incremental.checked_dependencies import StableBindingRef

ROOT = Path(__file__).resolve().parents[1]
INSTANCE = (('pkg', 'main.crk', 'fn', 'main'), ())
BINDINGS = {number: StableBindingRef(INSTANCE, number) for number in range(8)}


def _node(kind='expr', children=(), **attrs):
    return Node(kind, None, None, list(children), attrs)


def _reference_nodes(value):
    """The node walk that queues every list, tuple and dict value."""
    pending, seen, nodes = [value], set(), []
    while pending:
        item = pending.pop()
        if type(item) is Node:
            if id(item) in seen:
                continue
            seen.add(id(item))
            nodes.append(item)
            pending.extend(reversed(item.children))
            pending.extend(reversed(tuple(item.attrs.values())))
        elif type(item) in (tuple, list):
            pending.extend(reversed(item))
        elif type(item) is dict:
            pending.extend(reversed(tuple(item.values())))
    return nodes


def _reference_node_facts(nodes, binding_ids):
    """Node facts with every checked attribute frozen by ``_freeze`` alone."""
    facts, fallback = [], set()
    for node in nodes:
        selected = []
        for key in sorted(dependencies._CHECKED_NODE_ATTRS.intersection(node.attrs)):
            frozen = dependencies._freeze(node.attrs[key], binding_ids=binding_ids, key=key)
            if frozen is dependencies._UNSUPPORTED:
                fallback.add('unsupported checked node attribute: ' + key)
            else:
                selected.append((key, frozen))
        if selected:
            facts.append(('node', node.kind, tuple(selected)))
    return tuple(facts), fallback


def _instructions(function):
    """Exact number of bytecode instructions ``function`` executes."""
    monitoring = sys.monitoring
    tool = next((number for number in range(6) if monitoring.get_tool(number) is None), None)
    if tool is None:
        raise unittest.SkipTest('no free sys.monitoring tool id')
    count = 0

    def tick(code, offset):
        nonlocal count
        count += 1

    monitoring.use_tool_id(tool, 'a297-postdeps')
    monitoring.register_callback(tool, monitoring.events.INSTRUCTION, tick)
    monitoring.set_events(tool, monitoring.events.INSTRUCTION)
    try:
        function()
    finally:
        monitoring.set_events(tool, 0)
        monitoring.register_callback(tool, monitoring.events.INSTRUCTION, None)
        monitoring.free_tool_id(tool)
    return count


class WalkTests(unittest.TestCase):
    def assert_walk_matches(self, function):
        nodes, names = dependencies._walk_function(function)
        expected = _reference_nodes(function)
        self.assertEqual(len(nodes), len(expected))
        self.assertTrue(all(left is right for left, right in zip(nodes, expected)))
        self.assertEqual(names, {ty.name for ty in dependencies._iter_types(function)})
        return nodes, names

    def test_lists_are_queued_whenever_an_item_can_hold_a_node_or_type(self):
        inner = _node('inner', type=Ty('InnerType'))
        in_tuple = _node('in_tuple')
        in_dict = _node('in_dict', type=Ty('DictType'))
        shared = _node('shared', live_after=[1, 2])
        function = _node('fn', [
            _node('first', live_before=[], live_after=[0, 1, 2], deferred_live=[]),
            _node('mixed', scalars=[1, 'text', None, True, 2.5, b'x'],
                  nodes=[3, inner, 4, shared], after=[shared]),
            _node('nested', tuples=[(in_tuple,), 5], dicts=[{'value': in_dict}],
                  types=[Ty('Listed'), 6], sets=[frozenset({Ty('InSet')}), 7],
                  lists=[[[_node('deep', type=Ty('Deep'))]]]),
            _node('last', live_before=[2], other=(8, [9, _node('tupled')])),
        ], ret=Ty('Ret'))
        nodes, names = self.assert_walk_matches(function)
        self.assertEqual([node.kind for node in nodes], [
            'fn', 'first', 'mixed', 'inner', 'shared', 'nested', 'in_tuple', 'in_dict',
            'deep', 'last', 'tupled'])
        self.assertEqual(names, {'Ret', 'InnerType', 'DictType', 'Listed', 'InSet', 'Deep'})

    def test_scalar_list_length_does_not_change_the_walk_work(self):
        def walk(length):
            function = _node('fn', [_node('stmt', live_before=list(range(length)),
                                          live_after=list(range(length)))])
            return _instructions(lambda: dependencies._walk_function(function))

        self.assertEqual(walk(0), walk(400))

    def test_compiled_programs_match_the_reference_walk(self):
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.ir.ir import lower
        for name in ('record-buffer.crk', 'views.crk'):
            with self.subTest(name=name):
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(
                    ROOT / 'examples' / name)
                self.assertEqual(diagnostics, [])
                ir = lower(checker, stable_bindings=True)
                for function in ir.functions.values():
                    self.assert_walk_matches(function)


class FactTests(unittest.TestCase):
    def facts(self, nodes, binding_ids=BINDINGS):
        fallback = set()
        facts = dependencies._checked_facts(_node('fn'), nodes, binding_ids, (), fallback)
        return facts, fallback

    def assert_facts_match(self, nodes, binding_ids=BINDINGS):
        facts, fallback = self.facts(nodes, binding_ids)
        self.assertEqual((facts, fallback), _reference_node_facts(nodes, binding_ids))
        # Equal is not enough where True == 1: compare the spelled values too.
        self.assertEqual(repr(facts), repr(_reference_node_facts(nodes, binding_ids)[0]))
        return facts, fallback

    def test_binding_lists_and_numbers_freeze_as_before(self):
        nodes = [
            _node('known', binding=3, live_before=[], live_after=[0, 1], deferred_live=[1, 0]),
            _node('repeat', live_before=[0, 1], live_after=[0, 1]),
            _node('negative', binding=-1, live_after=[-1, 2], origins=[-1]),
            # True == 1 and hash(True) == hash(1): these must stay distinct.
            _node('one', live_after=[1]),
            _node('flag', live_after=[True]),
            _node('zero', live_after=[0]),
            _node('off', live_after=[False]),
            _node('mixed', live_after=[0, 'name', None], origins=[[0, 1], (2,)]),
            _node('tuple', live_after=(0, 1), arena_roots={2, 3}),
            _node('plain', readonly=True, mutable=False, arena_kind='device'),
        ]
        facts, fallback = self.assert_facts_match(nodes)
        self.assertEqual(fallback, set())
        self.assertEqual(facts[0], ('node', 'known', (
            ('binding', BINDINGS[3]), ('deferred_live', (BINDINGS[1], BINDINGS[0])),
            ('live_after', (BINDINGS[0], BINDINGS[1])), ('live_before', ()))))
        self.assertEqual(facts[2][2], (
            ('binding', -1), ('live_after', (-1, BINDINGS[2])), ('origins', (-1,))))

    def test_unknown_bindings_fail_closed_with_the_same_reasons(self):
        nodes = [
            _node('missing_number', binding=99, readonly=True),
            _node('missing_item', live_after=[0, 99], live_before=[1]),
            _node('missing_again', live_after=[0, 99], deferred_live=[99]),
            _node('negative_then_missing', origins=[-1, 99]),
        ]
        facts, fallback = self.assert_facts_match(nodes)
        self.assertEqual(fallback, {
            'unsupported checked node attribute: binding',
            'unsupported checked node attribute: live_after',
            'unsupported checked node attribute: deferred_live',
            'unsupported checked node attribute: origins'})
        self.assertEqual(facts, (
            ('node', 'missing_number', (('readonly', True),)),
            ('node', 'missing_item', (('live_before', (BINDINGS[1],)),))))

    def test_missing_or_empty_binding_index_matches_the_general_path(self):
        nodes = [_node('stmt', binding=1, live_before=[], live_after=[0], mutable=True)]
        for binding_ids in (None, {}):
            with self.subTest(binding_ids=binding_ids):
                self.assert_facts_match(nodes, binding_ids)
        self.assertEqual(self.facts(nodes, None)[1], {
            'unsupported checked node attribute: binding'})

    def test_conversions_are_not_carried_between_calls(self):
        nodes = [_node('stmt', live_after=[0, 1])]
        other = {0: StableBindingRef((INSTANCE[0], (('T', 'i32'),)), 0),
                 1: StableBindingRef((INSTANCE[0], (('T', 'i32'),)), 1)}
        first, _ = self.assert_facts_match(nodes)
        second, _ = self.assert_facts_match(nodes, other)
        self.assertNotEqual(first, second)
        self.assertEqual(self.facts(nodes, {0: BINDINGS[0]})[0], ())

    def test_repeated_lists_take_one_conversion_and_share_it(self):
        nodes = [_node('stmt', binding=index % 4, live_before=[0, 1, 2], live_after=[0, 1, 2],
                       deferred_live=[]) for index in range(50)]
        with patch.object(dependencies, '_freeze', wraps=dependencies._freeze) as freeze:
            facts, fallback = self.facts(nodes)
        # Binding numbers and lists of them need no general freeze at all.
        self.assertEqual(freeze.call_count, 0)
        self.assertEqual(fallback, set())
        self.assertEqual((facts, fallback), _reference_node_facts(nodes, BINDINGS))
        lists = {id(value) for _, _, selected in facts
                 for key, value in selected if key in ('live_before', 'live_after')}
        self.assertEqual(len(lists), 1)

    def test_compiled_summaries_keep_facts_and_do_less_general_freezing(self):
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.ir.ir import lower
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(
            ROOT / 'examples' / 'record-buffer.crk')
        self.assertEqual(diagnostics, [])
        ir = lower(checker, stable_bindings=True)
        binding_ids, _ = dependencies._binding_index(ir)
        saved = 0
        for function in ir.functions.values():
            nodes, _ = dependencies._walk_function(function)
            with patch.object(dependencies, '_freeze', wraps=dependencies._freeze) as freeze:
                facts = dependencies._checked_facts(_node('fn'), nodes, binding_ids, (), set())
                general = freeze.call_count
                expected, _ = _reference_node_facts(nodes, binding_ids)
                reference = freeze.call_count - general
            self.assertEqual(facts, expected)
            self.assertEqual(repr(facts), repr(expected))
            # The general path takes exactly one call for a binding number
            # or a list of them; every other value takes the same calls.
            direct = 0
            for node in nodes:
                for key in dependencies._BINDING_LIST_KEYS.intersection(node.attrs):
                    value = node.attrs[key]
                    if key in dependencies._CHECKED_NODE_ATTRS and (
                            type(value) is int and value >= 0 or type(value) is list
                            and all(type(item) is int and item >= 0 for item in value)):
                        direct += 1
            self.assertGreaterEqual(reference - general, direct)
            saved += direct
        self.assertGreater(saved, 0)
        summaries = dependencies.checked_function_dependencies(ir)
        self.assertEqual(summaries, dependencies.checked_function_dependencies(ir))
        self.assertTrue(any(not item.whole_program_fallback for item in summaries.values()))


if __name__ == '__main__':
    unittest.main()

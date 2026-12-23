"""Checked facts keep their frozen form when scalar and layout work is skipped."""
import unittest

from crank_lang.incremental import checked_dependencies as dependencies
from crank_lang.frontend.frontend import Node, Ty

_BINDING_FACTS = ('name', 'type', 'kind', 'parameter', 'mutable', 'origins',
                  'arena_roots', 'arena_kind', 'arena_device_region', 'owner_provenance')


def _reference_facts(function, nodes, binding_ids, local_binding_info, fallback):
    """Checked facts with every value frozen through ``_freeze`` alone."""
    freeze, unsupported = dependencies._freeze, dependencies._UNSUPPORTED
    facts = []
    for key in dependencies._CHECKED_FUNCTION_ATTRS:
        if key not in function.attrs:
            continue
        frozen = freeze(function.attrs[key], binding_ids=binding_ids, key=key)
        if frozen is unsupported:
            fallback.add('unsupported checked function attribute: ' + key)
        else:
            facts.append(('function', key, frozen))
    for node in nodes:
        selected = []
        for key in sorted(dependencies._CHECKED_NODE_ATTRS.intersection(node.attrs)):
            frozen = freeze(node.attrs[key], binding_ids=binding_ids, key=key)
            if frozen is unsupported:
                fallback.add('unsupported checked node attribute: ' + key)
            else:
                selected.append((key, frozen))
        if selected:
            facts.append(('node', node.kind, tuple(selected)))
    local_bindings = []
    for _, info in local_binding_info:
        if type(info) is not dict:
            continue
        ordinal = info.get('local_ordinal')
        if type(ordinal) is not int or ordinal < 0:
            fallback.add('binding lacks stable local ordinal')
            continue
        entry = []
        for key in _BINDING_FACTS:
            if key not in info:
                continue
            frozen = freeze(info[key], binding_ids=binding_ids, key=key)
            if frozen is unsupported:
                fallback.add('unsupported binding fact: ' + key)
            else:
                entry.append((key, frozen))
        local_bindings.append((ordinal, tuple(entry)))
    if local_bindings:
        facts.append(('bindings', tuple(sorted(local_bindings))))
    return tuple(facts)


def _node(kind, children=(), **attrs):
    return Node(kind, None, None, list(children), attrs)


class CheckedDependencyFactTests(unittest.TestCase):
    def setUp(self):
        instance = (('/m.crk', 'declaration', 'fn', 'main'), ())
        self.binding_ids = {index: dependencies.StableBindingRef(instance, index)
                            for index in range(3)}

    def assert_matches_reference(self, function, bindings=(), binding_ids=True):
        binding_ids = self.binding_ids if binding_ids is True else binding_ids
        nodes, _ = dependencies._walk_function(function)
        fallback, expected_fallback = set(), set()
        facts = dependencies._checked_facts(function, nodes, binding_ids, bindings, fallback, {})
        expected = _reference_facts(function, nodes, binding_ids, bindings, expected_fallback)
        self.assertEqual(facts, expected)
        self.assertEqual(repr(facts), repr(expected))
        self.assertEqual(fallback, expected_fallback)
        return facts, fallback

    def test_one_and_true_stay_distinct_for_binding_and_plain_keys(self):
        function = _node('fn', [
            _node('name', binding=1, mutable=True),
            _node('name', binding=True, mutable=1),
            _node('name', binding=-1, readonly=0),
            _node('name', binding=None, arena_kind='scratch', owner_provenance=b'raw'),
        ])
        facts, fallback = self.assert_matches_reference(function)
        self.assertEqual(fallback, set())
        self.assertEqual(facts[0], ('node', 'name', (('binding', self.binding_ids[1]), ('mutable', True))))
        self.assertIs(facts[1][2][0][1], True)
        self.assertIs(type(facts[1][2][1][1]), int)
        self.assertEqual(facts[2][2][0], ('binding', -1))

    def test_unknown_binding_and_unsupported_values_report_the_same_fallback(self):
        function = _node('fn', [
            _node('name', binding=7, live_after=[0, 1]),
            _node('name', live_before=[0, 9], mutable=object(), readonly=True),
            _node('name', origins={2, 1}, alias_mutable=1.5),
        ], using=None, mutable=object(), readonly=False)
        facts, fallback = self.assert_matches_reference(function)
        self.assertEqual(fallback, {'unsupported checked node attribute: binding',
                                    'unsupported checked node attribute: live_before',
                                    'unsupported checked node attribute: mutable',
                                    'unsupported checked function attribute: mutable'})
        self.assertIn(('node', 'name', (('live_after', (self.binding_ids[0], self.binding_ids[1])),)), facts)
        self.assertIn(('node', 'name', (('readonly', True),)), facts)

    def test_attribute_order_and_unchecked_attributes_do_not_change_selection(self):
        ty = Ty('i32')
        forward = _node('let', binding=0, live_after=[1], mutable=False, type=ty, note='x')
        backward = _node('let', note='x', type=ty, mutable=False, live_after=[1], binding=0)
        function = _node('fn', [forward, backward, _node('pad'), _node('pad', type=ty),
                                _node('expr', [forward], readonly=True)])
        facts, _ = self.assert_matches_reference(function)
        self.assertEqual(facts[0], facts[1])
        self.assertEqual([key for key, _ in facts[0][2]], ['binding', 'live_after', 'mutable'])
        self.assertEqual(len(facts), 3)

    def test_binding_facts_match_reference_with_and_without_binding_ids(self):
        bindings = (
            (0, {'local_ordinal': 1, 'name': 'b', 'type': Ty('slice', Ty('u8')), 'kind': 'let',
                 'parameter': False, 'mutable': True, 'origins': [0, 2], 'arena_roots': [],
                 'arena_kind': None, 'owner_provenance': ('own', 1)}),
            (1, {'local_ordinal': 0, 'name': 'a', 'type': Ty('i32'), 'origins': 1,
                 'arena_roots': [5], 'arena_device_region': object()}),
            (2, {'local_ordinal': -1, 'name': 'c'}),
            (3, {'name': 'd'}),
            (4, 'not a record'),
        )
        function = _node('fn', [_node('name', binding=0, live_after=[0])])
        facts, fallback = self.assert_matches_reference(function, bindings)
        self.assertEqual(fallback, {'binding lacks stable local ordinal',
                                    'unsupported binding fact: arena_roots',
                                    'unsupported binding fact: arena_device_region'})
        self.assertEqual(facts[-1][0], 'bindings')
        self.assertEqual([ordinal for ordinal, _ in facts[-1][1]], [0, 1])
        _, fallback = self.assert_matches_reference(function, bindings, binding_ids=None)
        self.assertIn('unsupported checked node attribute: binding', fallback)
        self.assertIn('unsupported binding fact: origins', fallback)

    def test_childless_and_shared_nodes_keep_walk_order(self):
        leaf = _node('leaf', binding=2)
        shared = _node('expr', [leaf, _node('empty')], live_after=[2])
        function = _node('fn', [shared, _node('empty'), shared, _node('tail', [leaf])])
        nodes, _ = dependencies._walk_function(function)
        self.assertEqual([node.kind for node in nodes], ['fn', 'expr', 'leaf', 'empty', 'empty', 'tail'])
        self.assert_matches_reference(function)


if __name__ == '__main__':
    unittest.main()

"""Address queries preserve every backing root without projecting unrelated owners."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Ty
from crank_lang.semantics import arena_provenance as arena


class Counted(dict):
    visits = 0

    def items(self):
        for pair in super().items():
            self.visits += 1
            yield pair


def analysis(tasks=False):
    ir = SimpleNamespace(records={}, functions={}, binding_info={1: {}}, task_functions=tasks)
    result = arena.ArenaProvenance(ir)
    result.values, result.aliases, result.read = {}, {}, {}
    result.enforce, result.defer_mode, result.tick = True, False, 7
    result.function_node = SimpleNamespace(value='current')
    return result


def node(kind, name, ty, *children):
    return SimpleNamespace(kind=kind, value=name, attrs={'resolved': ty, 'binding': 1}, children=children)


class ArenaSlabLookupTests(unittest.TestCase):
    def test_address_skips_sibling_fields_but_marks_the_read(self):
        roots = Counted({('field', str(i)) + arena.SLAB: frozenset({arena.Atom('local', i)})
                         for i in range(128)})
        check = analysis()
        check.values[1] = arena.Value(roots)
        owner = node('name', 'owner', Ty('Record'))
        field = node('member', '17', Ty('buffer', Ty('u8')), owner)
        item = node('index', None, Ty('u8'), field)
        expected = arena.at(roots, ('field', '17'))[arena.SLAB]
        self.assertEqual(roots.visits, 128)
        roots.visits = 0
        self.assertEqual(check.address(field), expected)
        self.assertEqual(check.address(item), expected)
        self.assertEqual(check.read, {1: 7})
        self.assertEqual(roots.visits, 0)

    def test_choice_paths_join_all_alternatives(self):
        one, two = ('variant', 1), ('variant', 2)
        roots = {one + arena.SLAB: {arena.Atom('local', 5)},
                 two + arena.SLAB: {arena.Atom('local', 7)}}
        for path in ((), one, two, ((one, two),), ((two, one),), ('variant', 3)):
            self.assertEqual(arena.slab_at(roots, path), arena.at(roots, path).get(arena.SLAB, set()))

    def test_scalar_reads_reuse_the_value_without_losing_deferred_dependencies(self):
        check = analysis()
        value = arena.Value()
        check.values[1] = value
        name = node('name', 'n', Ty('u8'))
        with patch.object(arena, 'Value', wraps=arena.Value) as constructed:
            for _ in range(64):
                self.assertEqual(check.expr(name), value)
            constructed.assert_not_called()
        atom = arena.Atom('local', 2)
        check.values[1] = arena.Value({}, frozenset({atom}))
        check.defer_mode, check.found = True, arena.Summary()
        self.assertEqual(check.expr(name), value)
        self.assertEqual(check.found.deferred, {atom})

    def test_task_sources_clear_and_annotations_remain_independent(self):
        check = analysis(tasks=True)
        atom = arena.Atom('local', 3)
        check.values[1] = arena.Value({}, frozenset({atom}))
        target = node('name', 'v', Ty('slice', Ty('u8')))
        check.annotate(1, target)
        self.assertEqual(check.sources[1], {('current', atom)})
        self.assertEqual(target.attrs['arena_roots'], [3])
        self.assertIsNot(target.attrs['arena_roots'], check.info[1]['arena_roots'])
        check.values[1] = arena.Value()
        check.annotate(1, target)
        self.assertEqual(check.sources[1], set())
        self.assertEqual(target.attrs['arena_roots'], [3])

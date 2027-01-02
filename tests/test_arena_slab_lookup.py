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
    def test_direct_loan_uses_current_backing_without_constructing_a_place(self):
        check = analysis()
        source = node('name', 'items', Ty('buffer', Ty('u8')))
        slab, backing = (frozenset({arena.Atom('local', n)}) for n in (3, 4))
        check.values[1] = arena.Value({arena.SLAB: slab}, backing)
        with patch.object(check, 'place', wraps=check.place) as place:
            for tick in range(32):
                check.tick = tick
                self.assertEqual(check.address(source), slab | backing)
                self.assertEqual(check.read[1], tick)
            place.assert_not_called()
            # A later alias with the same spelling must use its own path.
            check.aliases[1] = arena.Place(2, ('field', 'next'), backing)
            other = frozenset({arena.Atom('local', 5)})
            check.values[2] = arena.Value({('field', 'next') + arena.SLAB: other})
            check.tick += 1
            self.assertEqual(check.address(source), other | backing)
            self.assertEqual(check.read, {1: check.tick, 2: check.tick})
            place.assert_called_once_with(source)

    def test_system_allocations_keep_reads_and_resume_substitution_on_summary_growth(self):
        check = analysis()
        check.ir.foreign_functions = {}
        check.ir.call_parts = lambda call: (call.value, call.children)
        ty = Ty('slice', Ty('u8'))
        param = SimpleNamespace(attrs={'type': ty, 'mutable': False})
        check.ir.functions['read'] = SimpleNamespace(attrs={'params': [param], 'return': Ty('void')})
        system = frozenset({arena.Atom('system', 0)})
        check.summaries['read'] = summary = arena.Summary(allocates_from=system)
        check.found = arena.Summary()
        local = frozenset({arena.Atom('local', 3)})
        check.values[1] = arena.Value({arena.ELEMENT: local})
        call = node('call', 'read', Ty('void'), node('name', 'input', ty))
        with (patch.object(check, 'adapt', wraps=check.adapt) as adapt,
              patch.object(check, 'substitute_effects', wraps=check.substitute_effects) as substitute):
            check.call(call)
            self.assertEqual(check.read, {1: 7})
            self.assertEqual(check.found.allocates_from, system)
            adapt.assert_not_called()
            substitute.assert_not_called()
            # A recursive caller can acquire a parameter-dependent effect in the next round.
            summary.grow(arena.Summary(allocates_from=frozenset({arena.Atom('input', 0, arena.ELEMENT)})))
            check.tick = 8
            check.call(call)
            self.assertEqual(check.read, {1: 8})
            self.assertEqual(check.found.allocates_from, system | local)
            self.assertEqual(adapt.call_count, 1)
            self.assertEqual(substitute.call_count, 1)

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

    def test_buffer_growth_only_looks_up_the_slab_and_pop_projects_once(self):
        check = analysis()
        check.ir.foreign_functions = {}
        check.ir.call_parts = lambda call: (call.value, call.children)
        check.found = arena.Summary()
        slab = frozenset({arena.Atom('local', 2)})
        held = Counted({arena.ELEMENT + ('field', str(i)) + arena.SLAB: frozenset({arena.Atom('local', i)})
                        for i in range(128)})
        held[arena.SLAB] = slab
        check.values[1] = arena.Value(held)
        ty = Ty('buffer', Ty('Row'))
        target = node('prefix', 'mut', ty, node('name', 'items', ty))
        count = node('name', 'n', Ty('usize'))
        count.attrs['binding'] = 2
        check.call(node('call', 'buffer.grow', Ty('void'), target, count))
        self.assertEqual(check.found.allocates_from, slab)
        self.assertEqual(check.read, {1: 7, 2: 7})
        self.assertEqual(held.visits, 0)
        expected = arena.prefix(arena.project(dict(held), arena.ELEMENT), arena.SUCCESS)
        with patch.object(arena, 'project', wraps=arena.project) as project:
            result = check.call(node('call', 'buffer.pop', Ty('error', Ty('Row')), target))
            self.assertEqual(project.call_count, 1)
        self.assertEqual(result.pv, expected)
        self.assertEqual(held.visits, len(held))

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

    def test_slice_keeps_only_element_paths_and_both_backings_in_one_pass(self):
        check = analysis()
        first, second = frozenset({arena.Atom('local', 1)}), frozenset({arena.Atom('local', 2)})
        held = Counted({(): first, arena.SLAB: second, arena.ELEMENT: first,
                        arena.ELEMENT + arena.SLAB: second, arena.ELEMENT * 2 + arena.SLAB: first,
                        ('field', 'other') + arena.ELEMENT: first})
        value = arena.Value(held, first)
        expected = arena.prefix(arena.project(held, arena.ELEMENT), arena.ELEMENT)
        held.visits = 0
        with patch.object(arena, 'project', wraps=arena.project) as project:
            result = check.slice_value(value, second)
            project.assert_not_called()
        self.assertEqual(held.visits, len(held))
        self.assertEqual(result, arena.Value(expected, first | second))
        self.assertEqual(list(result.pv), list(expected))
        self.assertEqual(value.backing, first)
        self.assertEqual(check.slice_value(arena.Value({}, first), second), arena.Value({}, first | second))

    def test_empty_projections_still_read_indexes_and_observe_borrowed_storage(self):
        check = analysis()
        roots = frozenset({arena.Atom('local', 3)})
        check.values[1] = arena.Value({}, roots)
        check.defer_mode, check.found = True, arena.Summary()
        field = node('member', 'items', Ty('slice', Ty('u8')), node('name', 'record', Ty('Row')))
        index = node('name', 'at', Ty('usize'))
        index.attrs['binding'] = 2
        item = node('index', None, Ty('u8'), field, index)
        with patch.object(check, 'rooted', wraps=check.rooted) as rooted:
            self.assertEqual(check.expr(item), arena.Value())
            rooted.assert_not_called()
        self.assertEqual(check.read, {1: 7, 2: 7})
        self.assertEqual(check.found.deferred, roots)

    def test_pathless_error_adaptation_keeps_backing(self):
        check = analysis()
        value = arena.Value({}, frozenset({arena.Atom('local', 3)}))
        source = Ty('array', Ty('u8'), 4)
        target = Ty('error', Ty('slice', Ty('u8')), Ty('Error'))
        with patch.object(arena, 'prefix', wraps=arena.prefix) as prefix:
            self.assertEqual(check.adapt(value, source, target), value)
            prefix.assert_not_called()

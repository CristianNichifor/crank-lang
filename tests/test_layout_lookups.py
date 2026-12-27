"""Layout and access-plan lookups: bounded repeated work, per-target results, unchanged C text."""
import dataclasses
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from crank_lang.backends.shared import backend_layouts
from crank_lang.backends.shared.backend_access import AccessPlan, BoundsCheck, plan_index, plan_range
from crank_lang.backends.shared.backend_layouts import (Array, BackendLayouts, Pointer, Reference, Scalar,
                             Struct, Target, Union, NATIVE64, WASM32, calculate_layout)
from crank_lang.frontend.frontend import Ty, VOID

SOURCE = """type Base { x: u8, y: i64, z: [3]u16 }
type Row { a: u8, b: i64, c: [3]i32, d: u16, e: Base, f: f64 }
enum Choice { None, One(Row), Two([2]i16), Three(u8) }

fn at(values: []i32, index: usize) -> i32 { return values[index] }
fn part(values: []i32) -> []i32 { return values[1..3] }

fn main() -> i32 {
    let row = Row { a: 1, b: 2, c: [3]i32 { 1, 2, 3 }, d: 4, e: Base { x: 1, y: 2, z: [3]u16 { 1, 2, 3 } }, f: 1.5 }
    let choice = Choice.One(row)
    let values = [4]i32 { 1, 2, 3, 4 }
    match choice {
        Choice.One(found) { return at(part(view(values)), 0) + found.a as i32 }
        Choice.None { return 0 }
        Choice.Two(_) { return 1 }
        Choice.Three(_) { return 2 }
    }
}
"""

ACCESS_HELPERS = """static __attribute__((unused)) uni_u64 uni_index(uni_i64 index, uni_u64 length) {
    if ((uni_u64)index >= (uni_u64)length) uni_trap();
    return (uni_u64)index;
}
static __attribute__((unused)) void uni_range(uni_i64 start, uni_i64 end, uni_u64 length) {
#ifdef __wasm__
    if ((uni_u64)end > (uni_u64)length) uni_trap();
    if ((uni_u64)start > (uni_u64)end) uni_trap();
#else
    if ((uni_u64)end > (uni_u64)length || (uni_u64)start > (uni_u64)end) uni_trap();
#endif
}"""


def record(kind, *fields):
    return SimpleNamespace(kind=kind, attrs={}, children=[
        SimpleNamespace(value=name, attrs={'type': ty, **({'align': align[0]} if align else {})})
        for name, ty, *align in fields])


def fixtures():
    return {
        'Empty': record('record'),
        'Padded': record('record', ('a', Ty('u8')), ('b', Ty('i64')), ('c', Ty('u8'))),
        'Aligned': record('record', ('a', Ty('u8')), ('b', Ty('u32'), 16), ('c', Ty('u8'), 1)),
        'PointerBox': record('record', ('s', Ty('slice', Ty('u8'))), ('tail', Ty('u8'))),
        'Units': record('enum', ('a', VOID), ('b', VOID)),
        'Choice': record('enum', ('none', VOID), ('small', Ty('u8')), ('wide', Ty('Padded')),
                         ('boxed', Ty('PointerBox'))),
        'Slot': record('enum', ('empty', VOID), ('id', Ty('u32', Ty('Padded'), 'id'))),
        'Nested': record('record', ('first', Ty('u8')), ('items', Ty('array', Ty('Choice'), 2)),
                         ('text', Ty('str')), ('again', Ty('array', Ty('Choice'), 2))),
    }


def types():
    names = [Ty(name) for name in fixtures()]
    scalars = [Ty(name) for name in backend_layouts.SCALARS if name != 'void']
    built = [Ty('str'), Ty('ByteBuilder'), Ty('ref', Ty('Padded')), Ty('Ptr', args=(Ty('u8'),)),
             Ty('fn', VOID, None, (Ty('i32'),)), Ty('EnvPtr'), Ty('CFn', args=(Ty('fn', VOID),)),
             Ty('array', Ty('i64'), 0), Ty('array', Ty('Nested'), 3), Ty('slice', Ty('Nested')),
             Ty('buffer', Ty('Choice')), Ty('error', VOID), Ty('error', Ty('Nested')),
             Ty('array', Ty('array', Ty('PointerBox'), 2), 2)]
    return names + scalars + built


def reference_layout(layouts, rep, pointer):
    """The layout rules restated without any cache: a plain dict as Layout.dump() gives."""
    if isinstance(rep, Reference):
        return reference_layout(layouts, layouts.representation(rep.ty), pointer)
    if isinstance(rep, Scalar):
        return dict(kind='scalar', size=rep.size, alignment=rep.alignment)
    if isinstance(rep, Pointer):
        return dict(kind='pointer', size=pointer, alignment=pointer)
    if isinstance(rep, Array):
        element = reference_layout(layouts, rep.element, pointer)
        return dict(kind='array', size=element['size'] * rep.count, alignment=element['alignment'],
                    count=rep.count, stride=element['size'], element=element)
    size, alignment, fields = 0, 1, []
    for field in rep.fields:
        member = reference_layout(layouts, field.representation, pointer)
        own = max(member['alignment'], field.alignment)
        offset = 0
        if isinstance(rep, Struct):
            while size % own: size += 1
            offset, size = size, size + member['size']
        else:
            size = max(size, member['size'])
        alignment = max(alignment, own)
        fields.append(dict(name=field.name, offset=offset, layout=member))
    while size % alignment: size += 1
    return dict(kind='struct' if isinstance(rep, Struct) else 'union', size=size,
                alignment=alignment, fields=fields)


def has_pointer(layout):
    return (layout['kind'] == 'pointer' or any(has_pointer(f['layout']) for f in layout.get('fields', ()))
            or ('element' in layout and has_pointer(layout['element'])))


class CountedTy(Ty):
    """A type that counts how often a table hashes it."""
    hashed = 0

    def __hash__(self):
        CountedTy.hashed += 1
        return Ty.__hash__(self)


class LayoutLookupTests(unittest.TestCase):
    def test_result_payload_is_checked_once_per_error_enum_and_ir(self):
        class Variants(list):
            visits = 0

            def __iter__(self):
                self.visits += 1
                return super().__iter__()

        for payload in (VOID, Ty('Details')):
            enum = record('enum', ('Plain', VOID), ('Other', payload))
            enum.attrs['error_enum'] = True
            enum.children = Variants(enum.children)
            layouts = BackendLayouts({'E': enum})
            for value in (VOID, Ty('i32'), Ty('u64')):
                self.assertEqual(layouts.result_carries_data(Ty('error', value, Ty('E'))), payload != VOID)
            self.assertFalse(layouts.result_carries_data(Ty('error', VOID)))
            self.assertFalse(layouts.result_carries_data(Ty('E')))
            self.assertEqual(enum.children.visits, 1)

    def test_every_layout_matches_the_uncached_rules_on_both_targets(self):
        layouts = BackendLayouts(fixtures())
        differing = set()
        # Twice in each order: a table filled for one target never answers for the other.
        for order in (('native64', 'wasm32'), ('wasm32', 'native64')):
            registry = BackendLayouts(fixtures())
            for ty in types():
                dumps = {}
                for target in order:
                    with self.subTest(ty=str(ty), target=target, order=order):
                        pointer = 8 if target == 'native64' else 4
                        dumps[target] = registry.layout(ty, target).dump()
                        self.assertEqual(dumps[target], reference_layout(layouts, Reference(ty), pointer))
                        self.assertEqual(calculate_layout(Reference(ty), target, layouts.representation).dump(),
                                         dumps[target])
                # The targets differ exactly where a pointer is stored.
                self.assertEqual(dumps['native64'] != dumps['wasm32'], has_pointer(dumps['native64']), ty)
                if dumps['native64'] != dumps['wasm32']: differing.add(str(ty))
        self.assertLessEqual({'str', 'PointerBox', 'Choice', 'Nested', '[]Nested', 'ref Padded'}, differing)
        self.assertFalse({'Padded', 'Aligned', 'Units', 'Slot', 'u64', '[0]i64'} & differing)
        aligned = BackendLayouts(fixtures()).layout(Ty('Aligned'), 'wasm32')
        self.assertEqual(([f.offset for f in aligned.fields], aligned.size, aligned.alignment), ([0, 16, 20], 32, 16))

    def test_a_repeated_request_hashes_the_type_once_and_resolves_nothing(self):
        registry = BackendLayouts(fixtures())
        ty = CountedTy('array', Ty('Nested'), 3)
        first = {target: registry.layout(ty, target) for target in ('native64', 'wasm32')}
        self.assertIsNot(first['native64'], first['wasm32'])
        # A str holds a pointer, so its length sits at a different size of word.
        self.assertNotEqual(first['native64'], first['wasm32'])
        nested = {target: layout.fields[0].layout.element for target, layout in first.items()}
        self.assertEqual([nested[t].fields[2].layout.fields[0].layout.size for t in ('native64', 'wasm32')], [8, 4])
        rep = registry.representation(ty)
        resolved = []
        original = registry.representation
        registry.representation = lambda asked: resolved.append(asked) or original(asked)
        for target, same in (('native64', NATIVE64), ('wasm32', WASM32)):
            for spelling in (target, same, Target(same.name, same.pointer_size, same.pointer_alignment)):
                CountedTy.hashed = 0
                self.assertIs(registry.layout(ty, spelling), first[target])
                self.assertEqual(CountedTy.hashed, 1)
        self.assertEqual(resolved, [])
        CountedTy.hashed = 0
        self.assertIs(original(ty), rep)
        self.assertEqual(CountedTy.hashed, 1)
        # An inner type that one request completed is shared by the next.
        self.assertIs(nested['wasm32'], registry.layout(Ty('Nested'), 'wasm32'))
        self.assertIsNot(nested['wasm32'], registry.layout(Ty('Nested'), 'native64'))
        self.assertIs(nested['wasm32'].fields[1].layout, nested['wasm32'].fields[3].layout)
        self.assertEqual(resolved, [])

    def test_registries_and_targets_stay_separate(self):
        small = BackendLayouts({'Box': record('record', ('value', Ty('u8')))})
        wide = BackendLayouts({'Box': record('record', ('value', Ty('ref', Ty('u8'))), ('next', Ty('ref', Ty('u8'))), ('tail', Ty('u8')))})
        self.assertEqual([small.layout(Ty('Box'), t).size for t in ('wasm32', 'native64')], [1, 1])
        self.assertEqual([wide.layout(Ty('Box'), t).size for t in ('wasm32', 'native64')], [12, 24])
        self.assertEqual(small.layout(Ty('Box'), 'native64').size, 1)
        for unknown in ('native32', '', Target('native64', 4, 4), Target('wasm64', 8, 8), None, 64):
            with self.subTest(target=unknown), self.assertRaisesRegex(ValueError, 'Unsupported layout target'):
                wide.layout(Ty('Box'), unknown)
            with self.assertRaisesRegex(ValueError, 'Unsupported layout target'):
                calculate_layout(Struct((backend_layouts.Field('a', backend_layouts.SCALARS['u8']),)), unknown)
        # A failed request leaves nothing behind for either target.
        loop = BackendLayouts({'Loop': record('record', ('pad', Ty('u8')), ('self', Ty('Loop'))),
                               'Fine': record('record', ('pad', Ty('u8')))})
        for target in ('native64', 'wasm32', 'native64'):
            with self.assertRaisesRegex(ValueError, 'Recursive by-value representation: Loop'):
                loop.layout(Ty('Loop'), target)
            with self.assertRaisesRegex(ValueError, 'Missing element type'):
                loop.layout(Ty('slice'), target)
            self.assertEqual(loop.layout(Ty('Fine'), target).size, 1)
        with self.assertRaisesRegex(ValueError, 'Duplicate representation field: a'):
            calculate_layout(Union((backend_layouts.Field('a', backend_layouts.SCALARS['u8']),) * 2), 'wasm32')


class AccessPlanTests(unittest.TestCase):
    def test_plans_are_shared_immutable_and_unchanged(self):
        self.assertIs(plan_index(), plan_index())
        self.assertIs(plan_range(), plan_range())
        self.assertEqual(plan_index(), AccessPlan((('index', True), ('length', False)), (
            BoundsCheck('index', '>=', 'length', unsigned=True),), result='index'))
        self.assertEqual(plan_range(), AccessPlan((('start', True), ('end', True), ('length', False)), (
            BoundsCheck('end', '>', 'length', unsigned=True),
            BoundsCheck('start', '>', 'end', unsigned=True))))
        for plan in (plan_index(), plan_range()):
            self.assertIsInstance(plan.parameters, tuple)
            self.assertIsInstance(plan.checks, tuple)
            with self.assertRaises(dataclasses.FrozenInstanceError):
                plan.result = 'length'
            with self.assertRaises(dataclasses.FrozenInstanceError):
                plan.checks[0].relation = '<'


class EmittedCTests(unittest.TestCase):
    def emit(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.frontend.modules import compile_path
        from crank_lang.ir.ir import lower
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(SOURCE)
            _, checker, diagnostics, _ = compile_path(path)
        self.assertEqual(diagnostics, [])
        backend = CBackend(lower(checker))
        source, manifest = backend.generate()
        return backend, source, manifest

    def test_emitted_c_states_the_same_layouts_and_access_helpers(self):
        backend, source, manifest = self.emit()
        again, repeated, repeated_manifest = self.emit()
        self.assertEqual((source, manifest), (repeated, repeated_manifest))
        self.assertEqual(backend.access_helpers(), ACCESS_HELPERS)
        self.assertIn(ACCESS_HELPERS, source)
        self.assertIn(backend.layout_assertions(), source)
        described = backend.layout_manifest()
        self.assertEqual(described, again.layout_manifest())
        self.assertEqual(list(described['targets']), ['native64', 'wasm32'])
        fresh = BackendLayouts(backend.ir.records)
        row, choice = backend.ctype(Ty('Row')), backend.ctype(Ty('Choice'))
        for target, pointer in (('native64', 8), ('wasm32', 4)):
            table = described['targets'][target]
            self.assertEqual(list(table), [str(ty) for ty in backend.layout_types()])
            for ty in backend.layout_types():
                with self.subTest(target=target, ty=str(ty)):
                    expected = reference_layout(fresh, Reference(ty), pointer)
                    entry = table[str(ty)]
                    self.assertEqual((entry['size'], entry['alignment']), (expected['size'], expected['alignment']))
                    self.assertEqual(backend.layouts.layout(ty, target).dump(), fresh.layout(ty, target).dump())
                    name = backend.ctype(ty)
                    self.assertIn(f'_Static_assert(sizeof({name}) == {expected["size"]} && _Alignof({name}) == '
                                  f'{expected["alignment"]}, "layout mismatch: {name}");', source)
            self.assertEqual((table['Row']['size'], table['Choice']['size']), (64, 72))
            self.assertEqual((table['[]i32']['size'], table['[]i32']['fields'][0]['layout']['size']), (16, pointer))
        self.assertIn(f'_Static_assert(__builtin_offsetof({row}, f_e) == 32, "offset mismatch: {row}.f_e");', source)
        self.assertIn(f'_Static_assert(__builtin_offsetof({choice}, payload) == 8, "offset mismatch: {choice}.payload");', source)


if __name__ == '__main__':
    unittest.main()

"""Storage-layout checks, including independent Clang checks of emitted C."""
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest

from crank_lang.backends.shared.backend_layouts import (Array, BackendLayouts, Field, Pointer, Reference,
                             SCALARS, Struct, Union, NATIVE64, calculate_layout)
from crank_lang.frontend.frontend import Ty, VOID


def record(kind, *fields):
    return SimpleNamespace(kind=kind, attrs={}, children=[
        SimpleNamespace(value=name, attrs={'type': ty}) for name, ty in fields])


def fixtures():
    return {
        'Empty': record('record'),
        'Padded': record('record', ('a', Ty('u8')), ('b', Ty('i64')), ('c', Ty('u8'))),
        'PointerBox': record('record', ('s', Ty('slice', Ty('u8'))), ('tail', Ty('u8'))),
        'Units': record('enum', ('a', VOID), ('b', VOID)),
        'Choice': record('enum', ('none', VOID), ('small', Ty('u8')), ('wide', Ty('Padded'))),
        'Nested': record('record', ('first', Ty('u8')),
                         ('items', Ty('array', Ty('Choice'), 2))),
    }


class BackendLayoutTests(unittest.TestCase):
    def setUp(self):
        self.layouts = BackendLayouts(fixtures())

    def test_scalars_and_pointers(self):
        for target, pointer_size in [('wasm32', 4), ('native64', 8)]:
            for name, size in [('u8', 1), ('bool', 1), ('i32', 4), ('u32', 4),
                               ('f32', 4), ('i64', 8), ('u64', 8), ('usize', 8), ('f64', 8)]:
                with self.subTest(target=target, name=name):
                    layout = self.layouts.layout(Ty(name), target)
                    self.assertEqual((layout.size, layout.alignment), (size, size))
            pointer = calculate_layout(Pointer(Ty('u8')), target)
            self.assertEqual((pointer.size, pointer.alignment), (pointer_size, pointer_size))

    def test_descriptors_keep_64_bit_length(self):
        for target in ('wasm32', 'native64'):
            for ty in (Ty('str'), Ty('slice', Ty('u8')), Ty('buffer', Ty('i64'))):
                layout = self.layouts.layout(ty, target)
                # Every Buffer(T) shares one {data, len, capacity} descriptor;
                # views and strings keep {data, len}.
                size = 24 if ty.name == 'buffer' else 16
                self.assertEqual((layout.size, layout.alignment, layout.offset('len')), (size, 8, 8))
                self.assertEqual(layout.fields[0].layout.size, 4 if target == 'wasm32' else 8)
                if ty.name == 'buffer':
                    self.assertEqual(layout.offset('capacity'), 16)

    def test_empty_storage_and_padding(self):
        for target in ('wasm32', 'native64'):
            self.assertEqual(self.layouts.layout(Ty('Empty'), target).size, 1)
            empty = self.layouts.layout(Ty('array', Ty('i64'), 0), target)
            self.assertEqual((empty.size, empty.alignment, empty.fields[0].layout.count), (8, 8, 1))
            padded = self.layouts.layout(Ty('Padded'), target)
            self.assertEqual((padded.size, padded.alignment), (24, 8))
            self.assertEqual([f.offset for f in padded.fields], [0, 8, 16])

    def test_errors_enums_and_nested_offsets(self):
        for target in ('wasm32', 'native64'):
            # The code of a variant of Units, 0 for success, then the value.
            for payload, size, alignment, offsets in ((VOID, 8, 4, [0, 4]), (Ty('u8'), 8, 4, [0, 4]), (Ty('i64'), 16, 8, [0, 8])):
                error = self.layouts.layout(Ty('error', payload, Ty('Units')), target)
                self.assertEqual((error.size, error.alignment), (size, alignment))
                self.assertEqual([(f.name, f.offset) for f in error.fields], list(zip(('failed', 'value'), offsets)))
            units = self.layouts.layout(Ty('Units'), target)
            self.assertEqual((units.size, units.offset('payload', 'empty')), (8, 4))
            choice = self.layouts.layout(Ty('Choice'), target)
            self.assertEqual((choice.size, choice.offset('payload', 'v_3', 'f_b')), (32, 16))
            self.assertEqual(choice.offset('payload', 'v_2'), 8)
            nested = self.layouts.layout(Ty('Nested'), target)
            self.assertEqual(nested.offset('f_items', 'data', 1, 'payload', 'v_3', 'f_b'), 56)
            self.assertEqual(nested.size, 72)
            self.assertEqual(json.loads(json.dumps(nested.dump())), nested.dump())

    def test_references_preserve_c_type_identity(self):
        array = self.layouts.representation(Ty('array', Ty('Padded'), 3))
        self.assertEqual(array.fields[0].representation, Array(Reference(Ty('Padded')), 3))
        error = self.layouts.representation(Ty('error', Ty('Padded'), Ty('Units')))
        self.assertEqual(error.fields[1].representation, Reference(Ty('Padded')))
        enum = self.layouts.representation(Ty('Choice'))
        self.assertEqual([f.name for f in enum.fields[1].representation.fields], ['v_2', 'v_3'])
        self.assertEqual(enum.fields[1].representation.fields[1].representation, Reference(Ty('Padded')))

    def test_union_tail_padding_and_array_stride(self):
        rep = Union((Field('bytes', Array(SCALARS['u8'], 9)), Field('wide', SCALARS['i64'])))
        layout = calculate_layout(Array(rep, 3), 'wasm32')
        self.assertEqual((layout.size, layout.stride, layout.offset(2, 'wide')), (48, 16, 32))

    def test_explicit_failures(self):
        for ty in (VOID, Ty('missing'), Ty('array', Ty('u8'), -1),
                   Ty('array', Ty('u8'), None), Ty('array', VOID, 0), Ty('slice')):
            with self.subTest(ty=ty), self.assertRaises(ValueError):
                self.layouts.layout(ty, 'wasm32')
        with self.assertRaises(ValueError):
            self.layouts.layout(Ty('i32'), 'native32')
        for rep in (Struct(()), Union(()), Array(SCALARS['u8'], 0), Reference(Ty('i32'))):
            with self.assertRaises(ValueError):
                calculate_layout(rep, 'wasm32')
        recursive = BackendLayouts({'Loop': record('record', ('self', Ty('Loop')))})
        with self.assertRaisesRegex(ValueError, 'Recursive by-value'):
            recursive.layout(Ty('Loop'), 'native64')
        # Failure must not poison later independent requests.
        self.assertEqual(recursive.layout(Ty('u8'), 'native64').size, 1)
        recursive_pointer = BackendLayouts({'Loop': record('record', ('next', Ty('slice', Ty('Loop'))))})
        self.assertEqual(recursive_pointer.layout(Ty('Loop'), 'native64').size, 16)
        layout = self.layouts.layout(Ty('array', Ty('u8'), 2), 'native64')
        with self.assertRaises(KeyError):
            layout.offset('missing')
        with self.assertRaises(IndexError):
            layout.offset('data', 2)

    def test_repeated_child_dag_is_calculated_once_per_type_and_target(self):
        levels = 28
        records = {'R0': record('record', ('value', Ty('str')))}
        for i in range(1, levels):
            child = Ty(f'R{i - 1}')
            records[f'R{i}'] = record('record', ('left', child), ('right', child))
        registry = BackendLayouts(records)
        original = registry.representation
        calls = []

        def counted(ty):
            calls.append(ty)
            # Bound work deterministically instead of relying on a timing test.
            self.assertLessEqual(len(calls), levels + 1)
            return original(ty)

        registry.representation = counted
        root = Ty(f'R{levels - 1}')
        for target in ('native64', 'wasm32'):
            calls.clear()
            layout = registry.layout(root, target)
            self.assertEqual(len(calls), levels + 1)
            self.assertEqual(layout.size, 16 * 2 ** (levels - 1))
            self.assertIs(registry.layout(root, target), layout)
            current = layout
            for i in range(levels - 1, 0, -1):
                left, right = current.fields
                self.assertIs(left.layout, right.layout)
                self.assertIs(left.layout, registry.layout(Ty(f'R{i - 1}'), target))
                self.assertEqual(right.offset, left.layout.size)
                current = left.layout
            self.assertEqual(current.fields[0].layout.fields[0].layout.size,
                             8 if target == 'native64' else 4)
            self.assertEqual(len(calls), levels + 1)
        calls.clear()
        self.assertIs(registry.layout(root, NATIVE64), registry.layout(root, 'native64'))
        self.assertEqual(calls, [])
        # The standalone resolver API also shares repeated references per call.
        standalone = calculate_layout(Reference(root), 'native64', counted)
        self.assertEqual(len(calls), levels + 1)
        self.assertIs(standalone.fields[0].layout, standalone.fields[1].layout)

    def test_direct_resolver_cycles_fail_explicitly(self):
        for records in (
            {'A': record('record', ('self', Ty('A')))},
            {'A': record('record', ('b', Ty('array', Ty('B'), 1))),
             'B': record('enum', ('a', Ty('A')))},
        ):
            registry = BackendLayouts(records)
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, 'Recursive by-value'):
                    calculate_layout(Reference(Ty('A')), 'native64', registry.representation)
                with self.assertRaisesRegex(ValueError, 'Recursive by-value'):
                    registry.layout(Ty('A'), 'native64')
            self.assertEqual(registry.layout(Ty('i32'), 'native64').size, 4)
        # Even a resolver returning references directly must be guarded.
        with self.assertRaisesRegex(ValueError, 'Recursive by-value'):
            calculate_layout(Reference(Ty('A')), 'wasm32', lambda ty: Reference(ty))

    @unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
    def test_actual_emitter_layouts_with_clang(self):
        from crank_lang.backends.c.backend import CBackend, small_integer_typedefs
        from crank_lang.ir.ir import ProgramIR
        backend = CBackend(ProgramIR(records=fixtures()))
        types = [Ty(n) for n in SCALARS if n != 'void'] + [Ty('str')]
        types += [Ty(n) for n in fixtures()]
        types += [Ty(kind, elem, size) for kind, elem, size in (
            ('array', Ty('i64'), 0), ('array', Ty('Padded'), 3),
            ('slice', Ty('Padded'), None), ('buffer', Ty('u8'), None),
            ('error', VOID, None), ('error', Ty('Choice'), None))]
        names = {ty: backend.ctype(ty) for ty in types}
        # Use the runtime's actual typedefs, without its platform functions.
        runtime = Path(__file__).resolve().parents[1].joinpath('runtime/c/c_runtime.h').read_text()
        prelude = runtime.split('#ifdef __wasm__', 1)[0]
        prelude += small_integer_typedefs(SCALARS)
        prelude += '\n' + '\n'.join(decl for _, decl in backend.types.values())

        def assertions(layout, ctype, path=''):
            expression = f'(({ctype} *)0)->{path}' if path else f'*(({ctype} *)0)'
            result = [f'_Static_assert(sizeof({expression}) == {layout.size}, "size");',
                      f'_Static_assert(_Alignof(__typeof__({expression})) == {layout.alignment}, "alignment");']
            for field in layout.fields:
                child = f'{path}.{field.name}' if path else field.name
                result.append(f'_Static_assert(__builtin_offsetof(__typeof__({expression}), {field.name}) == {field.offset}, "offset");')
                result += assertions(field.layout, ctype, child)
            if layout.element:
                result += assertions(layout.element, ctype, path + '[0]')
            return result

        for target, triple in [('wasm32', 'wasm32-unknown-unknown'), ('native64', 'x86_64-unknown-linux-gnu')]:
            with self.subTest(target=target):
                checks = [line for ty, name in names.items()
                          for line in assertions(self.layouts.layout(ty, target), name)]
                process = subprocess.run(['clang', '-target', triple, '-std=c11', '-x', 'c',
                                          '-fsyntax-only', '-'], input=prelude + '\n' + '\n'.join(checks),
                                         text=True, capture_output=True)
                self.assertEqual(process.returncode, 0, process.stderr)


if __name__ == '__main__':
    unittest.main()

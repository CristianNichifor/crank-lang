"""Contract checks for the compiler-known SIMD vector type family."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.frontend.generic_data import vector_block_lanes
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.semantics.ownership import owns


IMPORT = 'import "base:simd"\n'
SHAPES = (
    ('i8', 16), ('u8', 16), ('i16', 8), ('u16', 8),
    ('i32', 4), ('u32', 4), ('f32', 4),
    ('i64', 2), ('u64', 2), ('f64', 2),
)


class SimdTypeTests(unittest.TestCase):
    def checked(self, source, modules=None):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, content in (modules or {}).items():
                (root / name).write_text(content, encoding='utf-8')
            path = root / 'main.crk'
            path.write_text(source, encoding='utf-8')
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            return lower(checker)

    def rejected(self, source, code=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source, encoding='utf-8')
            try:
                _, checker, diagnostics, _ = compile_path(path)
                if not diagnostics:
                    lower(checker)
            except Fault as fault:
                diagnostics = [fault.diagnostic]
            self.assertTrue(diagnostics, source)
            if code:
                self.assertEqual(diagnostics[0].code, code, diagnostics)

    def test_all_shapes_are_distinct_copyable_and_aligned(self):
        shapes = [(element, lanes * blocks, 16 * blocks)
                  for blocks in (1, 2) for element, lanes in SHAPES]
        fields = '\n'.join(f'{element}_{count}: simd.Vector({element}, {count})'
                           for element, count, _ in shapes)
        ir = self.checked(IMPORT + 'type Shapes {\n' + fields + '\n}\n'
                          'fn copy(x: Shapes) -> Shapes { let y = x let z = x return y }\n'
                          'fn main() {}\n')
        types = [field.attrs['type'] for field in ir.records['Shapes'].children]
        self.assertEqual(len(set(types)), len(shapes))
        layouts = BackendLayouts(ir.records)
        for ty, shape in zip(types, shapes, strict=True):
            with self.subTest(shape=shape):
                self.assertFalse(owns(ty, ir.records))
                declared = ir.records[ty.name].attrs["simd_shape"]
                self.assertEqual(vector_block_lanes(declared.elem) * (shape[2] // 16), declared.size)
                lane_field, = ir.records[ty.name].children
                self.assertTrue(lane_field.attrs['private'])
                self.assertEqual(lane_field.attrs['type'], Ty('array', Ty(shape[0]), shape[1]))
                for target in ('native64', 'wasm32'):
                    layout = layouts.layout(ty, target)
                    self.assertEqual((layout.size, layout.alignment), (shape[2], 16))
        for target in ('native64', 'wasm32'):
            layout = layouts.layout(Ty('Shapes'), target)
            self.assertEqual((layout.size, layout.alignment), (480, 16))
            self.assertEqual([field.offset for field in layout.fields],
                             list(range(0, 160, 16)) + list(range(160, 480, 32)))

    def test_aliases_imported_constants_and_generic_identity(self):
        source = """import "base:simd" as lanes
import dims.{WIDTH}
import family.{identity, Word}
type Scalar = i32
type Quad = lanes.Vector(Scalar, WIDTH * 2)
type Box(comptime T: Type) { value: T }
fn use(x: Quad) -> Quad {
    let a = identity(x)
    let b = identity(i32, WIDTH * 2, a)
    let boxed = Box(Word) { value: b }
    return boxed.value
}
fn main() {}
"""
        self.checked(source, {
            'dims.crk': 'pub const WIDTH: usize = 2\n',
            'family.crk': IMPORT + """pub type Word = simd.Vector(i32, 4)
pub fn identity(comptime T: Type, comptime N: usize, x: simd.Vector(T, N)) -> simd.Vector(T, N) {
    return x
}
""",
        })

    def test_wide_alias_and_inferred_lane_count(self):
        self.checked(IMPORT + """import dims.{WIDTH}
type Wide = simd.Vector(u8, WIDTH * 2)
fn last(comptime T: Type, comptime N: usize, v: simd.Vector(T, N)) -> T {
    return simd.extract(v, N - 1)
}
fn take(bytes: [32]u8) -> u8 {
    let v: Wide = simd.from_array(bytes)
    return last(v)
}
fn main() {}
""", {'dims.crk': 'pub const WIDTH: usize = 16\n'})

    def test_project_generic_vector_remains_an_ordinary_type(self):
        self.checked(IMPORT + """import "project:ordinary"
type Vector(comptime T: Type, comptime U: Type) { x: T, y: U }
fn f(x: Vector(i32, u32)) -> Vector(i32, u32) { return x }
fn g(x: ordinary.Vector(i32, u32)) -> ordinary.Vector(i32, u32) { return x }
export fn h(x: simd.Vector(i32, 4)) -> simd.Vector(i32, 4) { return x }
fn main() {}
""", {'ordinary.crk': 'pub type Vector(comptime T: Type, comptime U: Type) { x: T, y: U }\n'})

    def test_invalid_shapes_in_unused_declarations(self):
        for element, count in (
            ('bool', 16), ('usize', 2),
            ('Nominal', 4), ('Record', 4), ('Buffer(u8)', 4),
            ('i8', 8), ('i16', 4), ('i32', 0), ('u32', 12),
            ('i64', 3), ('f32', 2), ('f64', 5), ('i32', -1), ('i32', 'bool'),
        ):
            with self.subTest(element=element, count=count):
                self.rejected(IMPORT + 'distinct type Nominal = i32\ntype Record { x: i32 }\n'
                              f'fn unused(v: simd.Vector({element}, {count})) {{}}\n'
                              'fn main() {}\n', 'E385')

    def test_512_bit_shapes_remain_unsupported(self):
        for lane, count in SHAPES:
            with self.subTest(lane=lane):
                self.rejected(IMPORT + f'type Bad = simd.Vector({lane}, {count * 4})\nfn main() {{}}\n', 'E385')

    def test_invalid_shape_in_unused_alias_and_record(self):
        for decl in ('type Bad = simd.Vector(i32, 99)',
                     'type Bad { value: simd.Vector(i32, 99) }'):
            with self.subTest(decl=decl):
                self.rejected(IMPORT + decl + '\nfn main() {}\n', 'E385')

    def test_invalid_shape_arity(self):
        for shape in ('i32', 'i32, 4, u8'):
            with self.subTest(shape=shape):
                self.rejected(IMPORT + f'fn unused(v: simd.Vector({shape})) {{}}\n'
                              'fn main() {}\n', 'E385')

    def test_invalid_shape_after_generic_specialization(self):
        self.rejected(IMPORT + """fn take(comptime N: usize, x: simd.Vector(i32, N)) {}
fn call(x: simd.Vector(i32, 4)) { take(2, x) }
fn main() {}
""", 'E385')

    def test_ordinary_data_applications_still_reject_integer_arguments(self):
        self.rejected(IMPORT + """
type Box(comptime T: Type) { value: T }
fn bad(comptime N: usize, v: Box(N)) {}
fn main() {}
""", 'E130')

    def test_equal_size_shapes_are_not_assignable_or_castable(self):
        for left, right in (('i32, 4', 'u32, 4'), ('i32, 4', 'f32, 4'),
                            ('i16, 8', 'i64, 2'), ('u8, 32', 'i16, 16')):
            for expr in ('v', f'v as simd.Vector({right})'):
                with self.subTest(left=left, right=right, expr=expr):
                    self.rejected(IMPORT +
                                  f'fn bad(v: simd.Vector({left})) -> simd.Vector({right}) {{ return {expr} }}\n'
                                  'fn main() {}\n')

    def test_vector_cannot_be_constructed_or_indexed_as_an_array(self):
        for decl in (
            'fn bad(v: simd.Vector(i32, 4)) -> i32 { return v[0] }',
            'fn bad(v: simd.Vector(i32, 4)) -> [4]i32 { return v.lanes }',
            'fn bad() -> simd.Vector(i32, 4) { return simd.Vector(i32, 4) { lanes: [4]i32 { 1, 2, 3, 4 } } }',
        ):
            with self.subTest(decl=decl):
                self.rejected(IMPORT + decl + '\nfn main() {}\n')

    def test_embedding_and_array_stride(self):
        ir = self.checked(IMPORT + """import "base:mem"
type Embedded {
    tag: u8
    values: [2]simd.Vector(u64, 2)
    tail: u8
}
fn copy(x: Embedded) -> Embedded { return x }
fn reserve(allocator: mut Allocator) -> mem.Error!void {
    let values = try buffer.reserve(simd.Vector(u64, 2), mut allocator, 2)
}
fn main() {}
""")
        layouts = BackendLayouts(ir.records)
        for target in ('native64', 'wasm32'):
            with self.subTest(target=target):
                layout = layouts.layout(Ty('Embedded'), target)
                self.assertEqual((layout.size, layout.alignment), (64, 16))
                self.assertEqual([field.offset for field in layout.fields], [0, 16, 48])
                self.assertEqual(layout.fields[1].layout.fields[0].layout.stride, 16)
        backend = CBackend(ir)
        backend.ctype(Ty('Embedded'))
        manifest = backend.layout_manifest()
        for target in ('native64', 'wasm32'):
            self.assertEqual(manifest['targets'][target]['Embedded']['alignment'], 16)

    @unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
    def test_c_assertions_for_both_targets(self):
        ir = self.checked(IMPORT + """type Embedded {
    tag: u8
    value: simd.Vector(f32, 4)
}
fn copy(v: Embedded) -> Embedded { return v }
fn main() {}
""")
        backend = CBackend(ir)
        backend.ctype(Ty('Embedded'))
        source, _ = backend.generate()
        for flags in ((), ('--target=wasm32', '-ffreestanding')):
            with self.subTest(flags=flags):
                result = subprocess.run(['clang', '-std=c11', '-fsyntax-only', '-w',
                                         *flags, '-x', 'c', '-'], input=source,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_foreign_and_host_visible_signatures_reject_vectors(self):
        for declaration in (
            'extern "C" fn foreign(v: simd.Vector(i32, 4));',
            'export extern "C" fn host(v: simd.Vector(i32, 4)) {}',
            'export extern "C" fn host(v: [2]simd.Vector(i32, 4)) {}',
            'export extern "C" fn host(v: []simd.Vector(i32, 4)) {}',
            'type Nested { v: simd.Vector(i32, 4) }\nexport extern "C" fn host(v: Nested) {}',
            'fn pass(v: simd.Vector(i32, 4)) -> simd.Vector(i32, 4) { return v }\n'
            'export extern "C" fn host(v: simd.Vector(i32, 4)) -> simd.Vector(i32, 4) { return pass(v) }',
            'extern "C" type Foreign { v: simd.Vector(i32, 4) }\nextern "C" fn foreign(v: Foreign);',
        ):
            for width in (4, 8):
                signature = declaration.replace("i32, 4", f"i32, {width}")
                with self.subTest(declaration=signature):
                    self.rejected(IMPORT + signature + '\nfn main() {}\n', 'E389')


if __name__ == '__main__':
    unittest.main()

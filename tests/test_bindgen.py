"""crank bindgen: a C header read through Clang becomes Crank declarations that type-check."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

WINDOWS = sys.platform == 'win32'
PROGRAM = 'out/program.exe' if WINDOWS else 'out/program'
MODE = 'i32' if WINDOWS else 'u32'
FILE_TAG = '_iobuf' if WINDOWS else '_IO_FILE'

ROOT = Path(__file__).resolve().parents[1]
HEADER = ROOT / 'tests/fixtures/bindgen/demo.h'
LAYOUT = HEADER.with_name('layout.h')
PROMOTION = HEADER.with_name('promotion.h')


def crank(*words):
    return subprocess.run([sys.executable, str(ROOT / 'crank.py'), *words], capture_output=True, text=True, cwd=ROOT)


@unittest.skipUnless(shutil.which('clang'), 'needs clang')
class BindgenTest(unittest.TestCase):
    def test_declarations(self):
        done = crank('bindgen', str(HEADER))
        self.assertEqual(done.returncode, 0, done.stderr)
        for line in (
            'import "base:c"',
            'type demo_flags = u32',
            'type demo_real = f64',
            f'const DEMO_SMALL: {MODE} = 4',
            f'const DEMO_LAST: {MODE} = 5',
            'const DEMO_NEG: i32 = -1',
            'extern "C" type demo_point {\n    x: i32,\n    y: i32,\n}\ntype DemoPoint = demo_point',
            'extern "C" type demo_shape {\n    origin: demo_point,\n    scale: [3]f32,\n    visible: bool,\n    label: NullablePtr(c.Char),\n}',
            'extern "C" type demo_stream;',
            'extern "C" type demo_tagless {\n    only: i32,\n}\ntype DemoTagless = demo_tagless',
            'extern "C" fn demo_tagless_get(value: NullablePtr(demo_tagless)) -> i32;',
            'extern "C" fn demo_tagless_twice(value: demo_tagless) -> i32;',
            '    next: NullableMutPtr(demo_node),',
            'type demo_compare = CFn(fn(NullablePtr(c.Opaque), NullablePtr(c.Opaque)) -> i32)',
            'extern "C" fn demo_open(path: NullablePtr(c.Char), flags: demo_flags) -> NullableMutPtr(demo_stream);',
            'extern "C" fn demo_close(stream: NullableMutPtr(demo_stream));',
            'extern "C" fn demo_read(stream: NullableMutPtr(demo_stream), bytes: NullableMutPtr(u8), count: usize) -> usize;',
            'extern "C" fn demo_move(p: demo_point, dx: i32, dy: i64) -> demo_point;',
            'extern "C" fn demo_wide(v: c.UnsignedLongLong) -> c.LongLong;',
            f'extern "C" type {FILE_TAG};',
            f'extern "C" fn demo_dump(out: NullableMutPtr({FILE_TAG}), mode: {MODE}) -> i32;',
        ):
            self.assertIn(line, done.stdout)

    def test_refusals_name_the_reason(self):
        done = crank('bindgen', str(HEADER))
        for reason in (
            "skipped demo_bits: struct demo_bits has the bit field 'a'",
            'skipped demo_either: a union',
            'skipped demo_log: variable arguments (E210)',
            "skipped demo_bits_get: struct demo_bits has the bit field 'a'",
            "skipped demo_precise: 'long double' has no Crank type",
            'skipped demo_twice: a static or inline function has no symbol to link',
        ):
            self.assertIn('bindgen: ' + reason, done.stderr)
            self.assertIn('// ' + reason, done.stdout)
        for name in ('demo_log', 'demo_precise', 'demo_twice', 'demo_bits_get'):
            self.assertNotIn(f'fn {name}(', done.stdout)

    def test_macros_that_are_one_integer_become_constants(self):
        done = crank('bindgen', str(HEADER), '--match', '^DEMO_[A-Z]+$')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([line for line in done.stdout.splitlines() if line.startswith('const') and 'DEMO_FAST' not in line
                          and 'DEMO_SMALL' not in line and 'DEMO_LAST' not in line and 'DEMO_NEG' not in line and 'DEMO_POS' not in line], [
            'const DEMO_VERSION: i32 = 259',
            'const DEMO_LIMIT: u32 = 4096',
            'const DEMO_MINUS: i32 = -7',
            'const DEMO_BIG: i64 = 5000000000',
        ])
        self.assertIn('// skipped DEMO_SCALE: a macro that is a floating-point number, and Crank has no constant of type f64', done.stdout)
        self.assertIn('bindgen: skipped DEMO_HALF: a macro that is a floating-point number, and Crank has no constant of type f32', done.stderr)

    def test_match_keeps_what_the_match_needs(self):
        done = crank('bindgen', str(HEADER), '--match', '^demo_(open|move)$')
        self.assertEqual(done.returncode, 0, done.stderr)
        declared = [line for line in done.stdout.splitlines() if line.startswith(('extern', 'type', 'const'))]
        self.assertEqual(declared, [
            'extern "C" type demo_stream;',
            'type demo_flags = u32',
            'extern "C" fn demo_open(path: NullablePtr(c.Char), flags: demo_flags) -> NullableMutPtr(demo_stream);',
            'extern "C" type demo_point {',
            'type DemoPoint = demo_point',
            'extern "C" fn demo_move(p: demo_point, dx: i32, dy: i64) -> demo_point;',
        ])

    def test_output_type_checks_and_check_finds_a_changed_header(self):
        with tempfile.TemporaryDirectory() as folder:
            header, out = Path(folder) / 'demo.h', Path(folder) / 'demo.crk'
            part = Path(folder) / 'part.h'
            part.write_text('struct demo_part { int a; };\n')
            header.write_text('#include "part.h"\n' + HEADER.read_text() + 'int demo_part_get(struct demo_part p);\n')
            self.assertEqual(crank('bindgen', str(header), '--match', 'demo_', '-o', str(out)).returncode, 0)
            self.assertRegex(out.read_text(), r'// header: \S*demo\.h sha256 [0-9a-f]{64}\n// includes: \S*part\.h sha256 [0-9a-f]{64}\n')
            checked = crank('check', '--target', 'native', str(out))
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertEqual(crank('bindgen', '--check', str(out)).returncode, 0)
            self.assertEqual(crank('bindgen', str(header), '--check', str(out)).returncode, 0)
            part.write_text('struct demo_part { int a; };\n// a comment changes no declaration\n')
            changed = crank('bindgen', '--check', str(out))
            self.assertEqual(changed.returncode, 1)
            self.assertIn('error[E324]', changed.stderr)
            part.write_text('struct demo_part { int a; };\n')
            header.write_text(header.read_text() + 'int demo_added(int x);\n')
            self.assertEqual(crank('bindgen', '--check', str(out)).returncode, 1)

    def test_header_path_is_relative_to_the_generated_file(self):
        self.assertIn(f'// header: {HEADER.relative_to(ROOT)} sha256 ', crank('bindgen', str(HEADER)).stdout)
        with tempfile.TemporaryDirectory() as folder:
            header, out = Path(folder) / 'include/demo.h', Path(folder) / 'vendor/demo/demo.crk'
            header.parent.mkdir(); out.parent.mkdir(parents=True)
            header.write_text(HEADER.read_text())
            self.assertEqual(crank('bindgen', str(header), '-o', str(out)).returncode, 0)
            self.assertIn(f'// header: {Path("../../include/demo.h")} sha256 ', out.read_text())
            self.assertEqual(crank('bindgen', '--check', str(out)).returncode, 0)  # run from another folder
            header.write_text(HEADER.read_text() + 'int demo_added(int x);\n')
            self.assertEqual(crank('bindgen', '--check', str(out)).returncode, 1)

    def test_output_builds_against_the_header_and_calls_c(self):
        # --foreign-header compares every generated prototype and layout with the real header (E213).
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            subprocess.run(['clang', '-c', '-O2', str(HEADER.with_suffix('.c')), '-o', str(folder / 'demo.o')], check=True)
            bound = crank('bindgen', str(HEADER))
            (folder / 'main.crk').write_text(bound.stdout + '''
fn main() -> i32 {
    unsafe {
        print(demo_wide(DEMO_SMALL as u64) + 38)
        let moved = demo_move(DemoPoint { x: 1, y: 2 }, DEMO_MINUS, 30)
        print(moved.x + moved.y)
        print(demo_tagless_twice(DemoTagless { only: 21 }))  // typedef struct { ... } demo_tagless: no tag in C
    }
    return 0
}
''')
            built = crank('build', str(folder / 'main.crk'), '--target', 'native', '--foreign-object', str(folder / 'demo.o'),
                          '--foreign-header', str(HEADER), '-o', str(folder / 'out'))
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            ran = subprocess.run([str(folder / PROGRAM)], capture_output=True, text=True)
            self.assertEqual((ran.returncode, ran.stdout), (0, '42\n26\n42\n'))

    def test_struct_with_no_tag_is_compared_under_its_typedef_name(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / 'pair.h').write_text('typedef struct { int a; __INT64_TYPE__ b; } Pair;\n__INT64_TYPE__ pair_sum(Pair p);\n')
            (folder / 'pair.c').write_text('#include "pair.h"\n__INT64_TYPE__ pair_sum(Pair p) { return p.a + p.b; }\n')
            subprocess.run(['clang', '-c', str(folder / 'pair.c'), '-o', str(folder / 'pair.o')], check=True)
            main = 'fn main() -> i32 {\n    unsafe { print(pair_sum(Pair { a: 40, b: 2 })) }\n    return 0\n}\n'
            for field, problem in (('i64', None), ('i32', 'Pair.b type differs from the header'), (None, 'struct Other is not defined in the header')):
                record = f'extern "C" type Pair {{ a: i32, b: {field or "i64"} }}\n' + ('extern "C" type Other { a: i32 }\nextern "C" fn other(o: Other);\n' if field is None else '')
                (folder / 'main.crk').write_text(record + 'extern "C" fn pair_sum(p: Pair) -> i64;\n' + main)
                built = crank('build', str(folder / 'main.crk'), '--target', 'native', '--foreign-object', str(folder / 'pair.o'),
                              '--foreign-header', str(folder / 'pair.h'), '-o', str(folder / 'out'))
                with self.subTest(field=field):
                    if problem is None:
                        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
                        self.assertEqual(subprocess.run([str(folder / PROGRAM)], capture_output=True, text=True).stdout, '42\n')
                    else:
                        self.assertNotEqual(built.returncode, 0)
                        self.assertIn('E213', built.stdout + built.stderr)
                        self.assertIn(problem, built.stdout + built.stderr)

    def test_included_record_builds_with_pointer_and_by_value_imports(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source, obj = folder / 'main.crk', folder / 'promotion.o'
            subprocess.run(['clang', '-c', str(PROMOTION.with_suffix('.c')), '-o', str(obj)], check=True)
            bound = crank('bindgen', str(PROMOTION), '--match', '^packet_(ref|read|take)$')
            self.assertEqual(bound.returncode, 0, bound.stderr)
            self.assertEqual(bound.stderr, '')
            source.write_text(bound.stdout + """
fn main() -> i32 {
    unsafe {
        print(packet_read(packet_ref()) + packet_take(Packet { count: 40 }))
    }
    return 0
}
""")
            built = crank('build', str(source), '--target', 'native', '--foreign-object', str(obj),
                          '--foreign-header', str(PROMOTION), '-o', str(folder / 'out'))
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            ran = subprocess.run([str(folder / PROGRAM)], capture_output=True, text=True, check=True)
            self.assertEqual(ran.stdout, '42\n')

    def test_aligned_record_builds_and_passes_by_value(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source, obj = folder / 'main.crk', folder / 'layout.o'
            subprocess.run(['clang', '-c', str(LAYOUT.with_suffix('.c')), '-o', str(obj)], check=True)
            bound = crank('bindgen', str(LAYOUT), '--match', '^read_aligned$')
            self.assertEqual(bound.returncode, 0, bound.stderr)
            self.assertEqual(bound.stderr, '')
            main = '''
fn main() -> i32 {
    let payload = AlignedPayload { marker: 1, count: 36, tail: 3, end: 2 }
    unsafe {
        print(read_aligned(payload))
    }
    return 0
}
'''
            source.write_text(bound.stdout + main)
            build = ('build', str(source), '--target', 'native', '--foreign-object', str(obj),
                     '--foreign-header', str(LAYOUT), '-o', str(folder / 'out'))
            built = crank(*build)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            ran = subprocess.run([str(folder / PROGRAM)], capture_output=True, text=True, check=True)
            self.assertEqual(ran.stdout, '42\n')

            source.write_text(bound.stdout.replace('align(32) count:', 'count:') + main)
            mismatched = crank(*build)
            self.assertNotEqual(mismatched.returncode, 0)
            self.assertIn('E213', mismatched.stderr)
            self.assertIn('aligned_payload.count offset', mismatched.stderr)

            source.write_text(bound.stdout + main.replace('    unsafe {\n', '').replace('    }\n', ''))
            unchecked = crank('check', '--target', 'native', str(source))
            self.assertNotEqual(unchecked.returncode, 0)
            self.assertIn('E211', unchecked.stderr)

    def test_wide_enum_constants_records_and_calls(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            header = folder / 'wide.h'
            header.write_text('''#ifdef _WIN32
enum flags : unsigned long long { Low = 1u, High = 1ULL << 40, Next };
enum sign : long long { Minimum = -(1LL << 42), Zero = 0 };
#else
enum flags { Low = 1u, High = 1ULL << 40, Next };
enum sign { Minimum = -(1LL << 42), Zero = 0 };
enum flags;
#endif
enum flags echo(enum flags value);
enum sign shift(enum sign value);
struct pair { enum sign s; enum flags f; };
__UINT64_TYPE__ inspect(struct pair p);
''')
            (folder / 'wide.c').write_text('''#include "wide.h"
_Static_assert(__builtin_types_compatible_p(enum flags, __UINT64_TYPE__), "flags");
_Static_assert(__builtin_types_compatible_p(enum sign, __INT64_TYPE__), "sign");
enum flags echo(enum flags value) { return value; }
enum sign shift(enum sign value) { return value; }
__UINT64_TYPE__ inspect(struct pair p) { return p.s == Minimum ? p.f : 0; }
''')
            subprocess.run(['clang', '-c', str(folder / 'wide.c'), '-o', str(folder / 'wide.o')], check=True)
            selected = crank('bindgen', str(header), '--match', '^Low$')
            self.assertEqual(selected.returncode, 0, selected.stderr)
            self.assertIn('const Low: u64 = 1', selected.stdout)
            self.assertNotIn('const High', selected.stdout)
            bound = crank('bindgen', str(header))
            self.assertEqual(bound.returncode, 0, bound.stderr)
            self.assertNotIn('// skipped', bound.stdout)
            (folder / 'main.crk').write_text(bound.stdout + '''
fn main() -> i32 {
    unsafe {
        print(echo(High))
        print(shift(Minimum))
        print(inspect(Pair { s: Minimum, f: Next }))
    }
    return 0
}
''')
            built = crank('build', str(folder / 'main.crk'), '--target', 'native', '--foreign-object', str(folder / 'wide.o'),
                          '--foreign-header', str(header), '-o', str(folder / 'out'))
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            ran = subprocess.run([str(folder / PROGRAM)], capture_output=True, text=True, check=True)
            self.assertEqual(ran.stdout.splitlines(), ['1099511627776', '-4398046511104', '1099511627777'])

    def test_unrepresentable_enums_and_dependent_functions_are_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            header = Path(temp) / 'invalid.h'
            header.write_text('''enum invalid { Negative = -1, TooLarge = 0xffffffffffffffffULL };
enum __attribute__((packed)) small { Packed = 1 };
enum invalid bad(enum invalid value);
int tiny(enum small value);
enum unknown;
int unverified(enum unknown value);
''')
            bound = crank('bindgen', str(header))
            self.assertEqual(bound.returncode, 0, bound.stderr)
            for name in ('invalid', 'bad', 'small', 'tiny', 'unknown', 'unverified'):
                self.assertIn(f'// skipped {name}:', bound.stdout)
            self.assertNotIn('extern "C" fn', bound.stdout)
            self.assertNotIn('const ', bound.stdout)

    def test_unreadable_header(self):
        with tempfile.TemporaryDirectory() as folder:
            header = Path(folder) / 'broken.h'
            header.write_text('struct {;\n')
            done = crank('bindgen', str(header))
            self.assertEqual(done.returncode, 1)
            self.assertIn('bindgen: clang cannot read', done.stderr)


if __name__ == '__main__':
    unittest.main()

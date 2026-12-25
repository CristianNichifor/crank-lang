"""base:c native contract: C-layout records, nullable pointers and callbacks.

The C side declares its own struct with different field names: the C ABI
fixes layout, not names, so a by-value call proves the asserted layout.
"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.c_interop import c_record_layout, pointer_converts, nullability_violation
from crank_lang.frontend.frontend import Node, Ty
from tools.checks.conformance import checked
from tests.test_c_exports import PIC, PROGRAM_EXE

ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')

C_SOURCE = r'''
#include <stdint.h>
struct P { double x, y; };
int32_t call_twice(int32_t (*f)(int32_t), int32_t x) { return f(f(x)); }
double point_norm2(struct P p) { return p.x * p.x + p.y * p.y; }
int32_t is_null(const void *p) { return p == 0; }
'''

PROGRAM = '''import "base:c"

extern "C" type Point { x: f64, y: f64 }
extern "C" type Handle;

extern "C" fn call_twice(f: CFn(fn(i32) -> i32), x: i32) -> i32;
extern "C" fn point_norm2(p: Point) -> f64;
extern "C" fn is_null(p: NullablePtr(Handle)) -> i32;

extern "C" fn increment(x: i32) -> i32 {
    return x + 1
}

fn main() {
    unsafe {
        print(call_twice(c.function_of(increment), 40))
        print(point_norm2(Point { x: 3.0, y: 4.0 }))
        print(is_null(c.null(Handle)))
    }
}
'''

CALLBACK_OUTSIDE_FOREIGN_CALL = r'''
#include <stdint.h>
extern int32_t increment(int32_t);
int32_t call_twice(int32_t (*f)(int32_t), int32_t x) { return f(f(x)); }
double point_norm2(void) { return 0; }
int32_t is_null(const void *p) { return p == 0; }
__attribute__((constructor)) static void early(void) { increment(1); }
'''


def field(name, ty):
    return Node('field', None, name, attrs={'type': ty})


class LayoutTest(unittest.TestCase):
    def test_c_layout_pads_and_never_reorders(self):
        header = Node('type', None, 'Header', [field('tag', Ty('u32')), field('flags', Ty('u8')),
                                               field('len', Ty('u64'))], {'c_layout': True})
        self.assertEqual(c_record_layout(header, {'Header': header}), (16, 8, [0, 4, 8]))

    def test_pointer_conversions_only_widen(self):
        point = (Ty('u8'),)
        self.assertTrue(pointer_converts(Ty('NullablePtr', args=point), Ty('MutPtr', args=point)))
        self.assertFalse(pointer_converts(Ty('MutPtr', args=point), Ty('Ptr', args=point)))
        self.assertTrue(nullability_violation(Ty('Ptr', args=point), Ty('NullablePtr', args=point)))


class LayoutConstantTest(unittest.TestCase):
    def test_size_and_align_fold_to_the_c_layout(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text('import \"base:c\"\n\n'
                            'extern \"C\" type Header { tag: u32, flags: u8, len: u64 }\n\n'
                            'fn main() {\n    print(c.size_of(Header))\n    print(c.align_of(Header))\n'
                            '    print(c.size_of(Ptr(Header)))\n}\n')
            result = subprocess.run([sys.executable, ROOT / 'crank', 'run', path],
                                    capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stdout.split()[:3], ['16', '8', '8'], result.stderr)


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeCallbackTest(unittest.TestCase):
    def build(self, c_source, program=PROGRAM):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / 'foreign.c').write_text(c_source)
        (root / 'main.crk').write_text(program)
        subprocess.run([CLANG, '-std=c11', *PIC, '-c', root / 'foreign.c', '-o', root / 'foreign.o'], check=True)
        try:
            subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'native',
                            '--foreign-object', root / 'foreign.o', '-o', root / 'out', root / 'main.crk'],
                           check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            exc.add_note(exc.stdout + exc.stderr)
            raise
        return root / 'out'

    def test_a_record_needs_no_imported_function(self):
        out = self.build('', 'extern "C" type Point { x: i32, y: i32 }\nfn main() {\n'
                             '    let p = Point { x: 3, y: -4 }\n    print(p.x + p.y)\n}\n')
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, '-1\n'), result.stderr)

    def test_callback_struct_and_null_cross_the_boundary(self):
        out = self.build(C_SOURCE)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ['42', '25.0', '1'])
        header = (out / 'module.imports.h').read_text()
        self.assertIn('_Static_assert(sizeof(struct Point) == 16', (out / 'module.c').read_text())
        self.assertIn('struct Handle;', header)

    def test_callback_entered_outside_a_foreign_call_traps(self):
        out = self.build(CALLBACK_OUTSIDE_FOREIGN_CALL)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)

    def test_callback_from_another_thread_traps(self):
        # The foreign call raises the depth on the calling thread only.
        out = self.build(CALLBACK_FROM_OTHER_THREAD)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')

    def test_retained_callback_runs_inside_a_later_foreign_call(self):
        # docs/design/interop-design.md 1.5 item 4: the later call is inside another foreign call.
        out = self.build(CALLBACK_RETAINED)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split()[:2], ['40', '2.0'])


CALLBACK_FROM_OTHER_THREAD = r'''
#ifdef _WIN32
#include <windows.h>
#else
#include <pthread.h>
#endif
#include <stdint.h>
static int32_t (*callback)(int32_t);
static int32_t seen;
#ifdef _WIN32
static DWORD WINAPI other(void *unused)
#else
static void *other(void *unused)
#endif
{ (void)unused; seen = callback(1); return 0; }
int32_t call_twice(int32_t (*f)(int32_t), int32_t x) {
    callback = f;
#ifdef _WIN32
    HANDLE thread = CreateThread(NULL, 0, other, NULL, 0, NULL);
    if (!thread || WaitForSingleObject(thread, INFINITE) != WAIT_OBJECT_0) return 0;
    CloseHandle(thread);
#else
    pthread_t thread;
    pthread_create(&thread, 0, other, 0);
    pthread_join(thread, 0);
#endif
    return seen + x;
}
double point_norm2(void) { return 0; }
int32_t is_null(const void *p) { return p == 0; }
'''

CALLBACK_RETAINED = r'''
#include <stdint.h>
static int32_t (*kept)(int32_t);
int32_t call_twice(int32_t (*f)(int32_t), int32_t x) { kept = f; return x; }
double point_norm2(void) { return kept(1); }
int32_t is_null(const void *p) { return p == 0; }
'''


NON_NULL_C = r'''
#include <stdint.h>
struct H { int32_t id; };
static struct H one = { 7 };
struct H *maybe(int32_t x) { return x ? &one : 0; }
int32_t handle_id(const struct H *h) { return h->id; }
'''

NON_NULL_PROGRAM = '''import "base:c"

error Error { include c.Error }

extern "C" type Handle;

extern "C" fn maybe(x: i32) -> NullableMutPtr(Handle);
extern "C" fn handle_id(h: Ptr(Handle)) -> i32;

fn probe(x: i32) -> Error!i32 {
    unsafe {
        return handle_id(try c.non_null(maybe(x)))
    }
}

fn main() {
    let found = probe(1) catch -1
    let missing = probe(0) catch -1
    print(found)
    print(missing)
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeNonNullTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_try_non_null_fails_on_the_null_line(self):
        out = self.build(NON_NULL_C, NON_NULL_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['7', '-1'])

    def test_a_null_pointer_is_the_variant_of_the_module_enum(self):
        program = NON_NULL_PROGRAM.replace('error Error { include c.Error }\n\n', '').replace('-> Error!i32', '-> Failure!i32').replace(
            'return handle_id(try c.non_null(maybe(x)))', '''let found = c.non_null(maybe(x))
        return handle_id(try found)''').replace('let missing = probe(0) catch -1', '''let missing = probe(0) catch |e| {
        print(e, error_message(e), e == Failure.Null)
        return
    }''') + 'error Failure { Own, include c.Error }\n'
        out = self.build(NON_NULL_C, program)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout, 'Failure.Null c.non_null: null pointer true\n')


SLICE_C = r'''
#include <stddef.h>
#include <stdint.h>
struct P { double x, y; };
double sum_x(const struct P *p, size_t n) { double s = 0; for (size_t i = 0; i < n; i++) s += p[i].x; return s; }
void scale(int32_t *v, size_t n) { for (size_t i = 0; i < n; i++) v[i] *= 2; }
'''

SLICE_PROGRAM = '''extern "C" type Point { x: f64, y: f64 }

extern "C" fn sum_x(points: []Point) -> f64;
extern "C" fn scale(values: mut []i32);

fn main() {
    let a = Point { x: 1.5, y: 0.0 }
    let b = Point { x: 2.5, y: 0.0 }
    let points = [2]Point { a, b }
    mut values = [3]i32 { 1, 2, 3 }
    unsafe {
        print(sum_x(points))
        scale(mut values)
    }
    print(values[2])
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeSliceTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_record_and_scalar_slices_cross_as_pointer_and_count(self):
        out = self.build(SLICE_C, SLICE_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['4.0', '6'])


QSORT_PROGRAM = '''import "base:c"

extern "C" fn qsort(base: MutPtr(Opaque), n: u64, size: u64, cmp: CFn(fn(Ptr(Opaque), Ptr(Opaque)) -> i32));

extern "C" fn ascending(a: Ptr(Opaque), b: Ptr(Opaque)) -> i32 {
    unsafe {
        let x = c.read(c.cast(a, i32))
        let y = c.read(c.cast(b, i32))
        if x < y { return -1 }
        if x > y { return 1 }
        return 0
    }
}

fn main() {
    mut values = [5]i32 { 4, 1, 5, 2, 3 }
    unsafe {
        qsort(c.cast(c.pointer_of(mut values), Opaque), 5, c.size_of(i32) as u64, c.function_of(ascending))
    }
    print(values[0])
    print(values[4])
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeQsortTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_libc_qsort_calls_a_crank_comparator_in_place(self):
        out = self.build('int uni_test_unused(void) { return 0; }\n', QSORT_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['1', '5'])


WRITE_C = r'''
#include <stdint.h>
int32_t fill(int32_t *out, uint64_t count, int32_t (*step)(int32_t *, int64_t)) {
    int32_t last = 0;
    for (uint64_t i = 0; i < count; i++) last = step(out + i, (int64_t)i);
    return last;
}
'''

WRITE_PROGRAM = '''import "base:c"

extern "C" fn fill(out: MutPtr(i32), count: u64, step: CFn(fn(MutPtr(i32), i64) -> i32)) -> i32;

extern "C" fn store(slot: MutPtr(i32), index: i64) -> i32 {
    unsafe {
        c.write(slot, (index * 10) as i32)
        return c.read(c.offset(c.cast(slot, i32), 0))
    }
}

fn main() {
    mut values = [3]i32 { 0, 0, 0 }
    unsafe {
        print(fill(c.pointer_of(mut values), 3, c.function_of(store)))
    }
    print(values[2])
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeWriteTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_callback_writes_through_a_c_pointer_with_i64_arguments(self):
        out = self.build(WRITE_C, WRITE_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['20', '20'])


ERRNO_C = r'''
#include <errno.h>
#include <stdint.h>
int32_t fail_with(int32_t code) { errno = code; return -1; }
'''

ERRNO_PROGRAM = '''import "base:c"

extern "C" fn fail_with(code: i32) -> i32;

fn probe(code: i32) -> i32 {
    unsafe {
        let status = fail_with(code)
        if status < 0 {
            return c.errno()
        }
        return 0
    }
}

fn main() {
    print(probe(13))
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeErrnoTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_errno_on_the_failure_branch_reads_the_call_status(self):
        out = self.build(ERRNO_C, ERRNO_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['13'])


RECORD_RESULT_C = r'''
struct P { double x, y; };
struct P make_point(double x) { struct P p = { x, x * 2 }; return p; }
'''

RECORD_RESULT_PROGRAM = '''extern "C" type Point { x: f64, y: f64 }

extern "C" fn make_point(x: f64) -> Point;

fn main() {
    unsafe {
        let p = make_point(1.5)
        print(p.y)
    }
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeRecordResultTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_c_layout_record_returns_by_value(self):
        out = self.build(RECORD_RESULT_C, RECORD_RESULT_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['3.0'])


SLICE_FROM_C = r'''
#include <stdint.h>
static int32_t table[4] = {10, 20, 30, 40};
int32_t *values(void) { return table; }
int32_t third(void) { return table[2]; }
'''

SLICE_FROM_PROGRAM = '''import "base:c"

extern "C" fn values() -> Ptr(i32);

fn total(items: []i32) -> i32 {
    mut sum = 0
    for item in items {
        sum = sum + item
    }
    return sum
}

fn main() {
    unsafe {
        let view = c.slice_from(values(), 4)
        print(total(view))
        print(view[2])
    }
}
'''

MUT_SLICE_FROM_PROGRAM = '''import "base:c"

extern "C" fn values() -> MutPtr(i32);
extern "C" fn third() -> i32;

fn bump(items: mut []i32) {
    items[2] = items[2] + 1
}

fn main() {
    unsafe {
        bump(mut c.mut_slice_from(values(), 4))
        print(third())
    }
}
'''

LITERAL_COUNT_PROGRAM = '''import "base:c"

extern "C" fn values() -> Ptr(i32);

fn main() {
    unsafe {
        let view = c.slice_from(values(), 2 + 2)
        print(view[3])
        print(c.read(c.offset(values(), 4 - 2)))
    }
}
'''

SLICE_FROM_ESCAPE_PROGRAM = '''import "base:c"

extern "C" fn values() -> Ptr(i32);

fn leak() -> []i32 {
    unsafe {
        let view = c.slice_from(values(), 4)
        return view
    }
}

fn main() {
    print(leak()[0])
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeSliceFromTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_slice_from_views_c_memory_with_bounds(self):
        out = self.build(SLICE_FROM_C, SLICE_FROM_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['100', '30'])

    def test_mut_slice_from_writes_c_memory(self):
        out = self.build(SLICE_FROM_C, MUT_SLICE_FROM_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['31'])

    def test_literal_arithmetic_takes_the_type_of_the_count(self):
        # An unsuffixed sum is an i32 on its own: the u64 count and the i64 offset have to type it.
        out = self.build(SLICE_FROM_C, LITERAL_COUNT_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['40', '30'])

    def test_a_later_variable_is_not_a_slice_from_view(self):
        # The ids of freed bindings come back, so one function is not enough to see it.
        source = 'import "base:c"\nfn first(p: Ptr(u8)) -> u8 { unsafe { let t = c.slice_from(p, 4) return t[0] } }\n'
        source += ''.join(f'fn f{i}(n: u64) -> u64 {{ mut s: u64 = {i} for j in 0..3 {{ s += n }} return s }}\n' for i in range(30))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source + 'fn main() { print(f1(1)) }\n')
            checked(path)

    def test_returning_a_slice_from_view_is_e371(self):
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.build(SLICE_FROM_C, SLICE_FROM_ESCAPE_PROGRAM)
        self.assertIn('E371', caught.exception.stdout + caught.exception.stderr)


STORAGE_C = r'''
#include <stdint.h>
int32_t call_twice(int32_t (*f)(int32_t), int32_t x) { return f(f(x)); }
int32_t is_null(const void *p) { return p == 0; }
'''

STORAGE_PROGRAM = '''import "base:c"

extern "C" type Handle;

extern "C" fn call_twice(f: CFn(fn(i32) -> i32), x: i32) -> i32;
extern "C" fn is_null(p: NullablePtr(Handle)) -> i32;

extern "C" fn increment(x: i32) -> i32 {
    return x + 1
}

fn main() {
    unsafe {
        let f = c.function_of(increment)
        let h = c.null(Handle)
        print(call_twice(f, 40))
        print(is_null(h))
    }
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativePointerStorageTest(unittest.TestCase):
    build = NativeCallbackTest.build

    def test_cfn_and_null_pointer_bind_to_locals(self):
        out = self.build(STORAGE_C, STORAGE_PROGRAM)
        result = subprocess.run([out / PROGRAM_EXE], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['42', '1'])


HEADER_PROBE_C = r'''
struct Point { double x, y; };
struct Point make_point(double x) { struct Point p = { x, x * 2 }; return p; }
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class ForeignHeaderProbeTest(unittest.TestCase):
    def build(self, header):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / 'foreign.c').write_text(HEADER_PROBE_C)
        (root / 'main.crk').write_text(RECORD_RESULT_PROGRAM)
        (root / 'point.h').write_text(header)
        subprocess.run([CLANG, '-std=c11', *PIC, '-c', root / 'foreign.c', '-o', root / 'foreign.o'], check=True)
        return subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'native',
                               '--foreign-object', root / 'foreign.o', '--foreign-header', root / 'point.h',
                               '-o', root / 'out', root / 'main.crk'], capture_output=True, text=True)

    def test_matching_header_builds(self):
        result = self.build('struct Point { double x; double y; };\nstruct Point make_point(double x);\n')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_layout_mismatch_names_the_field(self):
        result = self.build('struct Point { float x; float y; };\nstruct Point make_point(double x);\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('E213', result.stderr + result.stdout)
        self.assertIn('Point.y offset differs from the header', result.stderr + result.stdout)

    def test_renamed_field_and_signature_are_reported(self):
        result = self.build('struct Point { double px; double y; };\nstruct Point make_point(float x);\n')
        output = result.stderr + result.stdout
        self.assertIn("Point.x is not a field of the header's struct Point", output)
        self.assertIn('make_point is declared with a different signature in the header', output)


if __name__ == '__main__':
    unittest.main()

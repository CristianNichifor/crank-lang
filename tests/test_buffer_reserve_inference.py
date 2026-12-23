"""buffer.reserve(mut allocator, capacity): the element type comes from the expected Buffer(Item)."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
CRANK = [sys.executable, str(ROOT / 'crank')]
FIXTURE = ROOT / 'tests/pass/buffer-reserve-inferred.crk'
POSITIONS = {'line', 'column', 'start', 'end', 'file'}
HEAD = '''import "base:mem"
type Pair(comptime T: Type) { left: T, right: T }
fn take(comptime T: Type, items: Buffer(T)) -> usize { return items.len }
fn make(comptime T: Type, heap: mut Allocator, n: usize) -> mem.Error!Buffer(T) { return try buffer.reserve(T, mut heap, n) }
'''


def body(text, result='mem.Error!void'):
    return HEAD + f'fn run(heap: mut Allocator) -> {result} {{\n{text}\n}}\n'


def code(source):
    try:
        _, _, checker, diagnostics = compile_source(source)
    except Fault as error:
        return error.diagnostic.code
    if diagnostics:
        return diagnostics[0].code
    try:
        lower(checker)
    except Fault as error:
        return error.diagnostic.code
    return None


def without_positions(value):
    if isinstance(value, dict):
        return {key: without_positions(item) for key, item in value.items() if key not in POSITIONS}
    if isinstance(value, list):
        return [without_positions(item) for item in value]
    return value


def lowered(source):
    _, _, checker, diagnostics = compile_source(source)
    assert not diagnostics, [d.message for d in diagnostics]
    return checker, without_positions(lower(checker).dump())


class Accepted(unittest.TestCase):
    PLACES = {
        'annotated local': ('    let a: Buffer({T}) = try buffer.reserve({E}mut heap, 4)', 'mem.Error!void'),
        'returned with try': ('    return try buffer.reserve({E}mut heap, 4)', 'mem.Error!Buffer({T})'),
        'returned union': ('    return buffer.reserve({E}mut heap, 4)', 'mem.Error!Buffer({T})'),
        'argument': ('    return take({T}, try buffer.reserve({E}mut heap, 4))', 'mem.Error!usize'),
        'pushed element': ('    mut rows = try buffer.reserve(Buffer({T}), mut heap, 1)\n'
                           '    try buffer.push(mut rows, try buffer.reserve({E}mut heap, 4))', 'mem.Error!void'),
    }

    def test_omitted_form_lowers_like_the_explicit_form(self):
        for element in ('u8', 'f64', 'Pair(i32)', 'Buffer(u8)'):
            for place, (text, result) in self.PLACES.items():
                with self.subTest(place=place, element=element):
                    omitted = body(text.format(T=element, E=''), result.format(T=element))
                    explicit = body(text.format(T=element, E=element + ', '), result.format(T=element))
                    checker, got = lowered(omitted)
                    self.assertEqual(got, lowered(explicit)[1])
                    self.assertEqual([call for _, call in checker.inferred_calls], [f'buffer.reserve({element}, ...)'])

    def test_generic_element(self):
        source = HEAD + 'fn fresh(comptime T: Type, heap: mut Allocator) -> mem.Error!Buffer(T) {{ return buffer.reserve({}mut heap, 2) }}\n' \
            'fn run(heap: mut Allocator) -> mem.Error!usize { let a = try fresh(u32, mut heap)\n return a.len }\n'
        source = source.replace('{{', '{', 1).replace('}}', '}', 1)
        self.assertEqual(lowered(source.replace('{}', ''))[1], lowered(source.replace('{}', 'T, '))[1])

    def test_explicit_form_is_unchanged(self):
        checker, _ = lowered(body('    let a: Buffer(u8) = try buffer.reserve(u8, mut heap, 4)'))
        self.assertEqual(checker.inferred_calls, [])
        self.assertEqual(code(body('    let a = try buffer.reserve(u8, mut heap, 4)')), None)

    def test_capacity_literal_keeps_its_rules(self):
        self.assertEqual(code(body('    let a: Buffer(u8) = try buffer.reserve(mut heap, 4)')), None)
        self.assertEqual(code(body('    let a: Buffer(u8) = try buffer.reserve(mut heap, 4.5)')), 'E103')
        self.assertEqual(code(body('    let n: i32 = 4\n    let a: Buffer(u8) = try buffer.reserve(mut heap, n)')), 'E103')
        self.assertEqual(code(body('    let a: Buffer(u8) = try buffer.reserve(mut heap, -1)')),
                         code(body('    let a: Buffer(u8) = try buffer.reserve(u8, mut heap, -1)')))

    def test_expected_type_reaches_an_ordinary_generic_under_try(self):
        self.assertEqual(code(body('    let a: Buffer(u8) = try make(mut heap, 4)')), None)
        self.assertEqual(lowered(body('    let a: Buffer(u8) = try make(mut heap, 4)'))[1],
                         lowered(body('    let a: Buffer(u8) = try make(u8, mut heap, 4)'))[1])

    def test_all_backends(self):
        run = subprocess.run([*CRANK, 'test', str(FIXTURE), '--backend', 'all'], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        for engine in ('', '[native] ', '[wasm] ', '[direct-wasm] '):
            self.assertIn(f'{engine}7/7 tests passed', run.stdout)

    def test_explain_generics_prints_the_rewritten_call(self):
        run = subprocess.run([*CRANK, 'check', str(FIXTURE), '--explain-generics'], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(':10: buffer.reserve(T, ...)', run.stdout)
        self.assertIn(':14: buffer.reserve(u16, ...)', run.stdout)
        self.assertIn(':59: buffer.reserve(Pair(i32), ...)', run.stdout)


class Rejected(unittest.TestCase):
    CASES = {
        # Unresolved: nothing gives the place a type.
        'unannotated local': ('    let a = try buffer.reserve(mut heap, 4)', 'E360'),
        'statement': ('    try buffer.reserve(mut heap, 4)', 'E360'),
        'handler block': ('    let a: Buffer(u8) = buffer.reserve(mut heap, 4) catch |e| { fail e }', 'E360'),
        # Ambiguous: the place is itself waiting for the same answer.
        'pending comptime parameter': ('    let n = take(try buffer.reserve(mut heap, 4))', 'E360'),
        # Conflicting: the place has a type that Buffer(Item) does not match exactly.
        'scalar': ('    let a: u32 = try buffer.reserve(mut heap, 4)', 'E360'),
        'slab': ('    let a: Slab(u8) = try buffer.reserve(mut heap, 4)', 'E360'),
        'slice': ('    let a: []u8 = try buffer.reserve(mut heap, 4)', 'E360'),
        'missing try': ('    let a: Buffer(u8) = buffer.reserve(mut heap, 4)', 'E360'),
        'explicit element against the place': ('    let a: Buffer(u8) = try buffer.reserve(u32, mut heap, 4)', 'E103'),
        # No spelling, and elements the explicit form refuses too.
        'array element': ('    let a: Buffer([4]u8) = try buffer.reserve(mut heap, 4)', 'E360'),
        'view element': ('    let a: Buffer([]u8) = try buffer.reserve(mut heap, 4)', 'E122'),
        # The other allocating builtins keep their one form.
        'slab_reserve': ('    let a: Slab(u8) = try slab_reserve(mut heap, 4)', 'E108'),
        'buffer': ('    let a: Buffer(u8) = try buffer(mut heap, 4)', 'E108'),
        'no capacity': ('    let a: Buffer(u8) = try buffer.reserve(mut heap)', 'E108'),
        'no mut': ('    let a: Buffer(u8) = try buffer.reserve(heap, 4)', 'E108'),
    }

    def test_cases(self):
        for name, (text, expected) in self.CASES.items():
            with self.subTest(name):
                self.assertEqual(code(body(text)), expected)

    def test_returned_union_of_another_type(self):
        self.assertEqual(code(body('    return buffer.reserve(mut heap, 4)', 'mem.Error!u32')), 'E360')

    def test_view_element_matches_the_explicit_form(self):
        self.assertEqual(code(body('    let a: Buffer([]u8) = try buffer.reserve([]u8, mut heap, 4)')), 'E122')

    def test_ordinary_generic_stays_strict(self):
        self.assertEqual(code(body('    let a = try make(mut heap, 4)')), 'E360')
        self.assertEqual(code(body('    let a: u32 = try make(mut heap, 4)')), 'E360')
        self.assertEqual(code(body('    let a: Buffer(u8) = make(mut heap, 4)')), 'E360')
        self.assertEqual(code(body('    let a: Buffer(u8) = try make(u32, mut heap, 4)')), 'E103')

    def test_reject_fixtures(self):
        for path in sorted(ROOT.glob('tests/reject/buffer-reserve-inferred-*.crk')):
            with self.subTest(path.name):
                run = subprocess.run([*CRANK, 'check', str(path)], cwd=ROOT, capture_output=True, text=True)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn('error[E360]', run.stdout + run.stderr)


class Invalidation(unittest.TestCase):
    """A cached check must not outlive the type that an omitted element was read from."""
    LIBRARY = '''module store
import "base:mem"
pub type Cells {{ items: Buffer({T}) }}
pub fn fresh(heap: mut Allocator) -> mem.Error!Buffer({T}) {{ return buffer.reserve(mut heap, 4) }}
'''
    MAIN = '''module main
import "base:mem"
import store.{{Cells, fresh}}
fn first(heap: mut Allocator) -> mem.Error!{T} {{
    mut cells = Cells {{ items: try buffer.reserve(mut heap, 2) }}
    try buffer.push(mut cells.items, 1)
    let more = try fresh(mut heap)
    return cells.items[0]
}}
fn main() {{}}
'''

    def check(self, folder, cache):
        return subprocess.run([*CRANK, 'check', str(folder / 'main.crk'), '--cache', cache], cwd=folder, capture_output=True, text=True)

    def test_dependency_edit_is_seen(self):
        for cache in ('on', 'verify'):
            with self.subTest(cache=cache), tempfile.TemporaryDirectory() as temporary:
                folder = Path(temporary)
                (folder / 'store.crk').write_text(self.LIBRARY.format(T='u8'))
                (folder / 'main.crk').write_text(self.MAIN.format(T='u8'))
                for _ in range(2):  # cold, then from the cache
                    run = self.check(folder, cache)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                # The field is now Buffer(u64): main's omitted element follows it and the u8 result no longer fits.
                (folder / 'store.crk').write_text(self.LIBRARY.format(T='u64'))
                run = self.check(folder, cache)
                self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn('E103', run.stdout + run.stderr)
                (folder / 'main.crk').write_text(self.MAIN.format(T='u64'))
                for _ in range(2):
                    run = self.check(folder, cache)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                # The place loses its Buffer type: the omitted element is undetermined again.
                written = 'mut cells = Cells { items: try buffer.reserve(mut heap, 2) }'
                self.assertIn(written, self.MAIN.format(T='u64'))
                (folder / 'main.crk').write_text(self.MAIN.format(T='u64').replace(
                    written, 'mut items = try buffer.reserve(mut heap, 2)\n    mut cells = Cells { items: move items }'))
                run = self.check(folder, cache)
                self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn('E360', run.stdout + run.stderr)


if __name__ == '__main__':
    unittest.main()

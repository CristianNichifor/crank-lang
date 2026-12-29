"""Records with `ref T` fields (docs/reference/stored-views.md, "Reference fields").

The fixture tests/pass/reference-fields.crk holds what is accepted, tests/reject/ref-field-*.crk
and mut-field-*.crk one refused program each. Here are the texts of the messages, the doors
that would give an optional reference, the module boundary, the tools, and the random
programs of tools/checks/ownership_programs.py with such records.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from tools.checks import ownership_programs as programs
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
CRANK = ROOT / 'crank'
FIXTURE = ROOT / 'tests' / 'pass' / 'reference-fields.crk'
TYPES = """type Options { depth: u64 }
type Pick { item: ref Options }
type Count { count: u64, r: ref u64 }
type Slot { box: Options, r: ref Options }
fn count(c: u64, n: ref u64) -> Count { return Count { count: c, r: ref n } }
"""
LIBRARY = """pub type Options { depth: u64 }
pub type Pick { private item: ref Options, n: u64 }
export fn pick(o: ref Options) -> Pick { return Pick { item: ref o, n: 1 } }
export fn depth(p: ref Pick) -> u64 { return p.item.depth }
"""


def drive(*body):
    return {'drive': ([], 'void', False, list(body))}


class ReferenceFieldTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def fault(self, body, types=TYPES):
        path = self.root / 'main.crk'
        path.write_text(types + body, encoding='utf-8')
        with self.assertRaises(Fault, msg=body) as caught:
            checked(path)
        return caught.exception.diagnostic

    def refused(self, code, body, types=TYPES):
        found = self.fault(body, types)
        self.assertEqual(found.code, code, f'{body}\n{found.message}')
        return found

    def crank(self, *words, cwd=None):
        return subprocess.run([sys.executable, CRANK, *words], capture_output=True, text=True, cwd=cwd or ROOT,
                              stdin=subprocess.DEVNULL)

    def test_the_fixture_gives_one_output_on_every_backend(self):
        expected = ['machine ends 1', 'machine ends 3', 'machine ends 6', 'machine ends 5', '19 35 12 434 298 65',
                    'guard ends 8', 'machine ends 8', 'machine ends 9', 'guard ends 8', 'machine ends 8', 'machine ends 1',
                    '18 true 0 11 12 6 17']
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = self.crank('run', '--backend', backend, FIXTURE)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout.splitlines()[:len(expected)], expected)

    def test_the_index_of_a_reference_is_checked_once_and_before_the_later_fields(self):
        body = ("""type Two { item: ref Options, n: u64 }
fn at(i: usize) -> usize { print("at", i) return i }
fn number(n: u64) -> u64 { print("number", n) return n }
fn two(list: []Options, i: usize) -> Two { return Two { item: ref list[at(i)], n: number(7) } }
fn main() {
    let list = [3]Options { Options { depth: 1 }, Options { depth: 2 }, Options { depth: 3 } }
    print(two(list[1..], 1).item.depth)
    let unused = two(list[1..], 2)
    print("never")
}
""")
        path = self.root / 'main.crk'
        path.write_text(TYPES + body, encoding='utf-8')
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = self.crank('run', '--backend', backend, path)
                self.assertEqual((run.returncode, run.stdout.splitlines()), (1, ['at 1', 'number 7', '3', 'at 2']), run.stderr)
                self.assertIn('error[R004]', run.stderr)

    def test_a_number_behind_a_field_is_read_from_a_lent_record_that_owns_something(self):
        path = self.root / 'main.crk'
        types = TYPES + 'type Work { items: Buffer(u64), n: ref u64, item: ref Options }\n'
        path.write_text(types + 'fn sum(w: ref Work) -> u64 { let item = w.item return w.n + item.depth }\nfn main() {}\n', encoding='utf-8')
        checked(path)
        self.refused('E122', 'fn take(w: ref Work) -> u64 { let items = w.items return items[0] }\nfn main() {}\n', types)

    def test_a_literal_names_the_place_with_ref_and_the_help_shows_how(self):
        start = 'fn main() { let o = Options { depth: 1 } '
        found = self.refused('E714', start + 'let p = Pick { item: o } print(p.item.depth) }\n')
        self.assertIn('Write item: ref o.', found.hint)
        found = self.refused('E714', 'type Outer { inner: Options }\n' + start
                             + 'let out = Outer { inner: Options { depth: 2 } } let p = Pick { item: out.inner } print(p.item.depth) }\n')
        self.assertIn('Write item: ref out.inner.', found.hint)
        found = self.refused('E714', 'fn main() { let p = Pick { item: ref Options { depth: 1 } } print(p.item.depth) }\n')
        self.assertIn('let kept = ', found.hint)

    def test_mut_before_a_field_type_is_an_error_but_for_a_view(self):
        for field in ('n: mut u64', 'o: mut Options', 'o: mut ref Options', 'all: mut [2]u8', 'list: mut Buffer(u8)'):
            with self.subTest(field=field):
                found = self.refused('E172', f'type Bad {{ {field} }}\nfn main() {{ }}\n')
                name, _, held = field.partition(': mut ')
                self.assertEqual(found.message, f'A record cannot hold mut {held}')
                self.assertIn(f'write {name}: {held}.' if held.startswith('ref') else f'Write {name}: {held} to store the value itself.', found.hint)
        self.refused('E172', 'type Bad(comptime T: Type) { item: mut T }\nfn main() { }\n')
        path = self.root / 'main.crk'
        path.write_text('trait Read { fn get(self: mut Self) -> u64 }\ntype Out { bytes: mut []u8, reader: mut dyn Read }\n'
                        'context Log { lines: mut u64 }\nfn main() { }\n', encoding='utf-8')
        checked(path)

    def test_temporary_argument_notes_follow_only_the_generic_result_lender(self):
        types = """type Pick(comptime T: Type) { value: ref T }
fn pick(comptime T: Type, other: ref T, item: ref T) -> Pick(T) {
    return Pick(T) { value: ref item }
}
"""
        local = """fn main() {
    let choice = pick(i32, 1, 2)
    print(choice.value)
}
"""
        returned = """fn choose(item: ref i32) -> Pick(i32) {
    return pick(i32, 1, 2)
}
fn main() {}
"""
        for code, body, repair, hint in [
                ("E171", local, local.replace("let choice", "let item: i32 = 2\n    let choice"), "with let"),
                ("E713", returned, returned, "ref parameter")]:
            with self.subTest(code=code):
                found = self.refused(code, body, types)
                self.assertEqual([(t.text, t.line) for _, t in found.notes], [("2", 6), ("item", 2)])
                self.assertIn("temporary storage", found.notes[0][0])
                self.assertIn(hint, found.hint)
                # The unrelated first argument can still use a temporary.
                path = self.root / 'main.crk'
                path.write_text(types + repair.replace("1, 2)", "1, ref item)"))
                checked(path)

    def test_generic_reference_diagnostic_marks_the_nested_slice_and_its_lender(self):
        from crank_lang.frontend.frontend import compile_source
        diagnostic, = compile_source("""type Names { keys: []u8 }
type Pick(comptime T: Type) { item: ref T }
fn inspect(row: Pick(Names)) {}
fn main() {}
""")[3]
        self.assertEqual(diagnostic.code, "E172")
        self.assertIn("item cannot borrow a type containing a slice", diagnostic.message)
        self.assertIn("Pass it separately", diagnostic.hint)
        self.assertEqual(diagnostic.token.text, "row")
        self.assertEqual([(t.text, t.line) for _, t in diagnostic.notes], [("item", 2), ("keys", 1)])

    def test_written_reference_to_slice_has_one_site(self):
        from crank_lang.frontend.frontend import compile_source
        diagnostic, = compile_source("type Pick(comptime T: Type) { item: ref []T }\nfn main() {}\n")[3]
        self.assertEqual(diagnostic.code, "E172")
        self.assertEqual(diagnostic.token.text, "item")
        self.assertEqual(diagnostic.notes, ())
        self.assertIn("slice field", diagnostic.hint)

    def test_unused_generic_references_require_storable_nested_fields(self):
        from crank_lang.frontend.frontend import compile_source
        for held in ('Oops!u8', 'ByteBuilder', 'u8'):
            with self.subTest(held=held):
                source = f"""error Oops {{ Bad }}
type Inner {{ held: {held} }}
enum Choice(comptime T: Type) {{ None, Some(T) }}
type Pick(comptime T: Type) {{ item: ref Choice(Inner), other: ref T }}
fn main() {{}}
"""
                diagnostics = compile_source(source)[3]
                self.assertEqual([d.code for d in diagnostics], [] if held == 'u8' else ['E172'])

    def test_a_record_is_not_made_to_refer_to_itself(self):
        # The four holes of the design, and the fifth: a number that a ref parameter took by address.
        for body in ('fn tie(s: mut Slot) { s.r = ref s.box }\n',
                     'fn tie(s: mut Slot) { s = Slot { box: Options { depth: 3 }, r: ref s.box } }\n',
                     'fn tie(s: mut Count) { s = count(1, s.count) }\n',
                     'fn tie(s: mut Count) -> u64 { let n: u64 = 2 s = count(1, n) return s.r }\n',
                     'fn tie(s: mut Count, n: ref u64) { s = Count { count: 1, r: ref n } }\n'):
            with self.subTest(body=body):
                self.refused('E245', body + 'fn main() { }\n')
        self.refused('E245', 'fn main() { let n: u64 = 3 mut c = count(7, n) c = count(1, c.count) c.count = 9 print(c.r) }\n')
        pattern = ('type Two { a: ref Options, b: ref Options }\nfn main() { mut first = Options { depth: 1 } let second = Options { depth: 2 } '
                   'let t = Two { a: ref first, b: ref second } let Two { a, b } = t first.depth = 4 print(a.depth + b.depth) }\n')
        self.refused('E172', pattern)

    def test_nothing_gives_an_optional_reference(self):
        doors = {'enum Found { Some(Pick), None }\n': 'cannot be a payload',
                 'enum Found { Some(ref Options), None }\n': 'Only a record can hold a reference',
                 'type Outer { pick: Pick, n: u64 }\nenum Found { Some(Outer), None }\n': 'cannot be a payload',
                 'type Chosen = Pick\nenum Found { Some(Chosen), None }\n': 'cannot be a payload',
                 'import "core:option"\nfn find(o: ref Options) -> option.Option(Pick) { return option.Option(Pick).None }\n': 'cannot be a type argument',
                 'type Box(comptime T: Type) { item: T }\nfn hold(o: ref Options) -> u64 { let b = Box(Pick) { item: Pick { item: ref o } } return 1 }\n':
                     'cannot be a type argument',
                 'fn same(comptime T: Type, x: T) -> T { return x }\nfn twice(o: ref Options) -> u64 { let p = same(Pick { item: ref o }) return 1 }\n':
                     'cannot be a type argument',
                 'import "core:option"\ntype Box(comptime T: Type) { item: ref T }\n'
                 'fn none() -> option.Option(Box(i32)) { return option.Option(Box(i32)).None }\n': 'cannot be a type argument'}
        for body, words in doors.items():
            with self.subTest(body=body):
                imports, rest = ('import "core:option"\n', body.split('\n', 1)[1]) if body.startswith('import') else ('', body)
                found = self.refused('E172', rest + 'fn main() { }\n', imports + TYPES)
                self.assertIn(words, found.message)

    def test_a_reference_has_no_built_in_identity(self):
        own = 'trait Hash { fn hash(self: ref Self) -> u64 }\n'
        outer = 'type Outer(comptime T: Type) { v: T, pick: Pick }\n'
        for trait, start in (('Equal', ''), ('Hash', own), ('sort.Ordered', 'import "core:sort"\n'),
                             ('format.Describe', 'import "core:format"\n')):
            for impl in (f'impl {trait} for Pick', f'impl(comptime T: Type) {trait} for Outer(T) where T: {trait}'):
                if impl.startswith('impl(') and trait == 'Equal': continue  # a generic Equal asks its fields first
                with self.subTest(impl=impl):
                    found = self.refused('E237', f'{impl} from fields\nfn main() {{ }}\n', start + TYPES + outer)
                    self.assertIn('by hand', found.message)
        start = 'fn main() { let o = Options { depth: 1 } let a = Pick { item: ref o } let b = Pick { item: ref o } '
        self.assertIn('no built-in equality', self.refused('E172', start + 'assert_equal(a, b) }\n').message)
        self.assertIn(self.fault(start + 'print(a == b) }\n').code, {'E172', 'E223'})
        self.refused('E193', start + 'print(a) }\n')

    def test_a_task_leaves_the_fields_without_its_stream(self):
        types = """import "core:host"
error Error { include task.Error }
type Options { depth: u64 }
type Out { stream: ref host.Stream }
type Run { out: Out, options: ref Options, n: u64 }
type Pair { a: host.Stream, b: host.Stream }
type Many { streams: []host.Stream }
fn say(out: Out) -> bool { return host.can_write(out.stream) }
fn can(stream: ref host.Stream) -> bool { return host.can_write(stream) }
fn deep(o: ref Options) -> u64 { return o.depth }
fn main() { }
"""
        start = 'let left = try spawn tasks, '
        for parameters, body in (('run: ref Run', start + 'say(run.out) print(run.n, run.options.depth)'),
                                 ('run: Run', start + 'say(run.out) let right = try spawn tasks, deep(run.options)'),
                                 ('pair: ref Pair', start + 'can(pair.a) let right = try spawn tasks, can(pair.b)'),
                                 ('many: Many', start + 'can(many.streams[0]) let right = try spawn tasks, can(many.streams[1])')):
            with self.subTest(body=body):
                path = self.root / 'main.crk'
                path.write_text(types + f'fn go({parameters}, ex: task.Executor) -> Error!void {{\n'
                                f'    try task_scope tasks = task.scope(ex, task.Policy.join_all) {{ {body} }}\n}}\n', encoding='utf-8')
                checked(path)

    def test_pairs_lend_the_map_through_a_local_iterator(self):
        types = """import "core:map"
fn first(counts: ref map.Map(u64)) -> map.Error!map.Pair(u64) {
    let rows = map.pairs(counts)
    for row in rows { return row }
    fail map.Error.KeyNotFound
}
fn first_key(counts: ref map.Map(u64)) -> []u8 {
    let rows = map.pairs(counts)
    for row in rows { return row.key }
    return ""
}
"""
        start = """    mut heap = system_allocator()
    mut counts = try map.new(u64, mut heap, 1)
    try map.set(mut counts, "a", 1)
"""
        main = 'fn main() -> map.Error!void {\n' + start
        path = self.root / 'main.crk'
        path.write_text(types + main + """
    let pair = try first(counts)
    assert(pair.key == first_key(counts) and pair.value == 1)
    try map.set(mut counts, "a", 2)
}
""", encoding='utf-8')
        run = self.crank('run', '--backend', 'interpreter', path)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.refused('E713', 'fn escape() -> map.Error!map.Pair(u64) {\n' + start +
                     '    return try first(counts)\n}\nfn main() {}\n', types)
        for code, fetch, use in [('E715', 'try first(counts)', 'held.value'), ('E172', 'first_key(counts)', 'held')]:
            self.refused(code, main + f'    let held = {fetch}\n' +
                         '    try map.set(mut counts, "a", 2)\n    print(' + use + ')\n}\n', types)

    def test_record_with_inline_storage_still_lends_itself(self):
        self.refused('E713', """
type Mixed { n: u64, source: ref u64 }
type Number { value: ref u64 }
fn field(row: ref Mixed) -> Number { return Number { value: ref row.n } }
fn escape(n: ref u64) -> Number {
    let row = Mixed { n: 1, source: ref n }
    return field(row)
}
fn main() {}
""", '')

    def test_only_an_argument_that_can_carry_a_reference_lends(self):
        types = TYPES + """type Size { n: u64, on: bool }
fn pick(a: ref Options, b: ref Options, first: bool) -> Pick { if first { return Pick { item: ref a } } return Pick { item: ref b } }
fn sized(a: ref Options, size: Size) -> Pick { return Pick { item: ref a } }
"""
        start = 'fn run(i: u64) -> u64 { let a = Options { depth: 1 } let b = Options { depth: 2 } let size = Size { n: i, on: i == 9 } '
        for body in ('mut k = pick(a, b, true) k = pick(a, b, i == 9) ', 'mut k = pick(a, b, true) k = pick(a, b, size.on) ',
                     'mut k = sized(a, Size { n: 1, on: true }) k = sized(a, size) '):
            with self.subTest(body=body):
                path = self.root / 'main.crk'
                path.write_text(types + start + body + 'return k.item.depth }\nfn main() { print(run(5)) }\n', encoding='utf-8')
                checked(path)
        self.refused('E245', start + 'mut k = sized(a, size) k = sized(b, size) return k.item.depth }\nfn main() { }\n', types)
        self.refused('E245', 'fn main() { let n: u64 = 3 let m: u64 = 4 mut c = count(1, n) c = count(1, m) print(c.r) }\n')

    def project(self, main):
        (self.root / 'lib.crk').write_text(LIBRARY, encoding='utf-8')
        (self.root / 'main.crk').write_text('import "project:lib"\n' + main, encoding='utf-8')
        return self.root / 'main.crk'

    def test_a_private_reference_field_borrows_across_modules(self):
        start = 'fn main() { mut o = lib.Options { depth: 3 } let p = lib.pick(o) '
        checked(self.project(start + 'print(lib.depth(p), p.n) o.depth = 4 }\n'))
        with self.assertRaises(Fault) as caught:
            checked(self.project(start + 'o.depth = 4 print(lib.depth(p)) }\n'))
        self.assertEqual(caught.exception.diagnostic.code, 'E715')
        for body in ('fn main() { let o = lib.Options { depth: 3 } let p = lib.Pick { item: ref o, n: 1 } print(p.n) }\n',
                     start + 'print(p.item.depth) }\n'):
            with self.subTest(body=body), self.assertRaises(Fault):
                checked(self.project(body))

    def test_an_impl_from_fields_sees_a_reference_of_another_module(self):
        with self.assertRaises(Fault) as caught:
            checked(self.project('type Mine { n: u64, pick: lib.Pick }\nimpl Equal for Mine from fields\nfn main() { }\n'))
        found = caught.exception.diagnostic
        self.assertEqual(found.code, 'E237')
        self.assertIn('which holds a reference', found.message)

    def test_the_check_cache_gives_the_answer_of_a_new_check(self):
        main = self.project('fn main() { mut o = lib.Options { depth: 3 } let p = lib.pick(o) print(lib.depth(p)) o.depth = 4 }\n')
        for cache in ('on', 'verify', 'on'):
            run = self.crank('check', '--cache', cache, main, cwd=self.root)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        main.write_text(main.read_text(encoding='utf-8').replace('print(lib.depth(p)) o.depth = 4', 'o.depth = 4 print(lib.depth(p))'),
                        encoding='utf-8')
        for cache in ('on', 'verify', 'off'):
            run = self.crank('check', '--cache', cache, main, cwd=self.root)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn('error[E715]', run.stdout + run.stderr)

    def test_the_interface_of_a_module_says_what_holds_a_reference(self):
        new = self.project('fn main() { }\n').with_name('lib.crk')
        shown = self.crank('api', new)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn('pub type Pick { private item: ref Options, n: u64 }\n    // holds: reference\n', shown.stdout)
        self.assertIn('pub fn pick(o: ref Options) -> Pick\n    // result: view of o\n', shown.stdout)
        old = self.root / 'old' / 'lib.crk'
        old.parent.mkdir()
        old.write_text(LIBRARY.replace('private item: ref Options', 'private item: Options')
                       .replace('item: ref o', 'item: Options { depth: o.depth }'), encoding='utf-8')
        compared = self.crank('api', new, '--compare', old)
        self.assertEqual(compared.returncode, 1, compared.stdout + compared.stderr)
        self.assertIn('Pick declaration changed', compared.stdout)
        self.assertRegex(compared.stdout, r'pick inferred interface changed.*borrow')

    def test_the_formatter_keeps_the_fixture(self):
        copy = self.root / 'copy.crk'
        copy.write_text(FIXTURE.read_text(encoding='utf-8'), encoding='utf-8')
        run = self.crank('fmt', '--check', copy)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


class RandomProgramTests(unittest.TestCase):
    """Records with a reference field in tools/checks/ownership_programs.py."""

    def programs_of(self, form, field):
        name, ty = 'w1.k.item' if form == 'wrap' else 'w1.item', 'T' if field else 'P'
        made = [('let', 'x1', True, 'P', ('make', 'P', None, (('new', 'T', 1), ('new', 'F', 2)))),
                ('view', name, ('part', 'x1', f'keep:{form}:{ty}:{field}'))]
        use, move = ('print', ('read', name, ty)), ('do', ('call', 'eatP', (('move', 'x1'),)))
        return drive(*made, use, move), {'moved': drive(*made, move, use),
                                         'changed': drive(*made, ('set', 'x1', 'b', ('new', 'F', 3)), use)}

    def test_the_text_of_each_form(self):
        texts = {form: programs.source({'': self.programs_of(form, field)[0]}, [0])
                 for form, field in (('literal', 'a'), ('call', ''), ('wrap', 'a'))}
        self.assertIn('let w1 = KeepT { item: ref x1.a, n: 0 }\n    print("p", w1.item.id)', texts['literal'])
        self.assertIn('let w1 = keepP(ref x1)\n    print("p", w1.item.b.id)', texts['call'])
        self.assertIn('let w1 = WrapT { k: KeepT { item: ref x1.a, n: 0 }, n: 1 }\n    print("p", w1.k.item.id)', texts['wrap'])
        self.assertIn('type KeepT { item: ref T, n: i32 }', texts['wrap'])
        self.assertNotIn('KeepF', texts['wrap'])  # only what the program names

    def test_the_model_knows_a_record_whose_owner_moved_or_changed(self):
        for form, field in (('literal', 'a'), ('call', ''), ('wrap', 'a')):
            right, wrong = self.programs_of(form, field)
            with self.subTest(form=form):
                self.assertEqual(programs.judge(right, [0])[0], 'right')
                self.assertEqual(programs.judge(wrong['moved'], [0]), ('wrong', 'use of a view whose owner was moved'))
                self.assertEqual(programs.judge(wrong['changed'], [0]), ('wrong', 'use of a view whose owner was changed'))

    def test_generic_reference_fields_release_the_owner_after_the_last_read(self):
        valid = {}
        with tempfile.TemporaryDirectory() as work:
            for index, (right, wrong) in enumerate(programs.generic_record_pairs()):
                valid[f'p{index}_'] = right
                source = programs.source({'': wrong}, [0])
                with self.subTest(index=index):
                    self.assertEqual(programs.judge(right, [0])[0], 'right')
                    self.assertEqual(programs.judge(wrong, [0])[0], 'wrong')
                    code, message, _ = programs.check(source, work)
                    self.assertEqual(code, 'E715', source + message)
            # Check all accepted specializations together, including copies of inferred results.
            source = programs.source(valid, [0])
            self.assertIn('Held(P) { item: ref x1 }', source)
            self.assertIn('held(ref x1.a)', source)
            self.assertIn('heldBuffer(ref x1.a)', source)
            self.assertIn('let w1 = w1Original', source)
            code, message, _ = programs.check(source, work)
            self.assertEqual(code, 'ok', message)

    def test_some_seeds_write_records_and_the_others_did_not_change(self):
        with patch.object(programs, 'RECORDS', True):
            forced = [programs.source({'': programs.generate(seed)}) for seed in range(40)]
        self.assertGreater(sum('Keep' in text or 'keep' in text for text in forced), 20)
        self.assertTrue(any('Wrap' in text for text in forced))
        plain = [programs.Generator(seed) for seed in range(60)]
        self.assertTrue(any(made.records for made in plain))
        for made in plain:
            if not made.records:
                self.assertNotIn('Keep', programs.source({'': made.program}))

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
    @unittest.skipIf(sys.platform == 'win32', 'the sanitizers of this check need a POSIX Clang')
    def test_the_compiler_agrees_with_the_model_and_a_checker_that_forgets_is_found(self):
        from crank_lang.semantics import origins
        with patch.object(programs, 'RECORDS', True):
            counts, findings, outcomes = programs.campaign(range(24), 1, few=4)
        self.assertEqual(findings, [])
        self.assertGreater(counts['run on native'], 6)
        real = origins.Origins.expression

        def forgets(self, node, *rest, **more):  # `ref place` borrows nothing
            found = real(self, node, *rest, **more)
            return {origins.STATIC} if node.kind == 'prefix' and node.value == 'ref' else found

        for form, field in (('literal', 'a'), ('call', ''), ('wrap', 'a')):
            right, wrong = self.programs_of(form, field)
            for how, program in wrong.items():
                with self.subTest(form=form, how=how), tempfile.TemporaryDirectory() as work:
                    self.assertIsNone(programs.examine(program, work, []))  # refused
                    self.assertIsNone(programs.examine(right, work, ['interpreter', 'native']))
                    with patch.object(origins.Origins, 'expression', forgets):
                        self.assertEqual(programs.examine(program, work, [])[0], 'wrong program accepted')


if __name__ == '__main__':
    unittest.main()

"""G1: comptime arguments inferred from runtime argument types, rewritten to the explicit form."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
OMITTED = ROOT / 'tests/pass/generic-inference.crk'
EXPLICIT = ROOT / 'tests/fixtures/generic_inference/explicit.crk'
POSITIONS = {'line', 'column', 'start', 'end', 'file'}
KEEP = 'fn keep(comptime T:Type, x:T)->T { return x }\n'
ITER = '''import "base:iter"
type Ring { len: u64 }
impl iter.Iterable for Ring {
    fn start(self: ref Ring) -> u64 { return 0 }
    fn has_item(self: ref Ring, cursor: u64) -> bool { return cursor < self.len }
    fn item(self: ref Ring, cursor: u64) -> i32 { return 7 }
    fn advance(self: ref Ring, cursor: u64) -> u64 { return cursor + 1 }
}
fn last(comptime T: Type, c: ref T, fallback: T.Item) -> T.Item where T: iter.Iterable {
    mut found: T.Item = fallback
    for x in c { found = x }
    return found
}
'''
FOR_MUT = '''import "base:iter"
type Cells { a: [2]i32 }
impl iter.MutableIterable for Cells {
    fn start(self: ref Cells) -> usize { return 0 }
    fn has_item(self: ref Cells, cursor: usize) -> bool { return cursor < 2 }
    fn item(self: mut Cells, cursor: usize) -> mut i32 { return mut self.a[cursor] }
    fn advance(self: ref Cells, cursor: usize) -> usize { return cursor + 1 }
}
fn fill(comptime C: Type, c: mut C, z: C.Item) where C: iter.MutableIterable {
    for mut x in c { x = z }
}
'''
FIRST = 'fn first(comptime T:Type, comptime N:usize, xs:[N]T)->T where N>=1 { return xs[0] }\n'


def without_positions(value):
    if isinstance(value, dict):
        return {key: without_positions(item) for key, item in value.items() if key not in POSITIONS}
    if isinstance(value, list):
        return [without_positions(item) for item in value]
    return value


def lowered(source):
    _, _, checker, diagnostics = compile_source(source)
    assert not diagnostics, [d.message for d in diagnostics]
    return checker, lower(checker).dump()


def code(source):
    if source.startswith('import '):
        # Imports need file-based compilation.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text('module main\n' + source)
            try:
                _, checker, diagnostics, _ = compile_path(path)
            except Fault as error:
                return error.diagnostic.code
            return diagnostics[0].code if diagnostics else None
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        return diagnostics[0].code
    try:
        lower(checker)
    except Fault as error:
        return error.diagnostic.code
    return None


class StripExplicitComptime:
    """Check a program with every inferable explicit comptime block removed first."""

    def __init__(self):
        self.skipped, self.stripped, self.original = set(), 0, frontend.Checker.call

    def __enter__(self):
        outer = self

        def call(checker, n):
            callee = n.children[0]
            fn = checker.functions.get(callee.value) if callee.kind == 'name' else None
            key = (n.token.file, n.token.start)
            if fn is None or key in outer.skipped or fn.attrs.get('foreign'):
                return outer.original(checker, n)
            params = fn.attrs['params']
            comptime = sum(1 for p in params if p.attrs['comptime'])
            if not comptime or len(n.children) - 1 != len(params):
                return outer.original(checker, n)
            del n.children[1:1 + comptime]
            try:
                result = outer.original(checker, n)
            except Fault as error:
                if not getattr(error, 'blamed', False):
                    error.blamed = True
                    outer.skipped.add(key)
                raise
            outer.stripped += 1
            return result
        frontend.Checker.call = call
        return self

    def __exit__(self, *exc):
        frontend.Checker.call = self.original


class GenericInferenceTests(unittest.TestCase):
    def test_four_backends_agree_with_the_explicit_form(self):
        want = subprocess.run([sys.executable, ROOT / 'crank', 'run', EXPLICIT],
                              capture_output=True, timeout=120).stdout
        self.assertEqual(want.split(), b'5 7 4 7 8 9 42 8 42 11 4'.split())
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', OMITTED, '--backend', backend],
                                     capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, want)

    def test_omitted_form_lowers_to_the_explicit_ir(self):
        omitted = OMITTED.read_text().split('test "')[0]
        checker, ir = lowered(omitted)
        _, explicit = lowered(EXPLICIT.read_text())
        self.assertEqual(without_positions(ir), without_positions(explicit))
        self.assertEqual(len(checker.inferred_calls), 12)
        self.assertIn('first(u8, 3, ...)', [text for _, text in checker.inferred_calls])

    def test_every_inferable_corpus_call_lowers_to_identical_ir(self):
        paths = sorted([*ROOT.glob('examples/*.crk'), *ROOT.glob('tests/pass/*.crk')])
        paths = [p for p in paths if p != OMITTED and ('comptime' in p.read_text() or 'import core' in p.read_text())]
        stripped = programs = 0
        for path in paths:
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                continue
            want = json.dumps(lower(checker).dump(), sort_keys=True, default=str)
            with StripExplicitComptime() as strip:
                for _ in range(400):
                    strip.stripped = 0
                    try:
                        _, checker, diagnostics, _ = compile_path(path)
                    except Fault as error:
                        diagnostics = [error.diagnostic]
                    if not diagnostics:
                        break
                    self.assertIn(diagnostics[0].code, {'E360', 'E361'}, (path, diagnostics[0].message))
                else:
                    self.fail(f'{path} never settled')
                got = json.dumps(lower(checker).dump(), sort_keys=True, default=str)
            with self.subTest(path=path.name):
                self.assertEqual(got, want)
            stripped += strip.stripped
            programs += bool(strip.stripped)
        # Only the fixtures for the explicit form still spell the arguments out;
        # crank fix type-arguments proved the rest when it removed theirs.
        self.assertGreater(stripped, 20)
        self.assertGreaterEqual(programs, 5)

    def test_callback_inference_has_same_ir_as_explicit_call(self):
        source = ('fn apply(comptime T: Type, f: ref fn(usize) -> T) -> T { return f(4) }\n'
                  'fn main(){ let a%s = apply(%sfn (n) { return n+1 }) print(a) }')
        for annotation in ('', ': usize'):
            _, explicit = lowered(source % (annotation, 'usize, '))
            checker, inferred = lowered(source % (annotation, ''))
            self.assertEqual(without_positions(inferred), without_positions(explicit))
            self.assertEqual([text for _, text in checker.inferred_calls], ['apply(usize, ...)'])

    def test_inference_from_results(self):
        apply = 'fn apply(comptime T: Type, f: ref fn(usize) -> T) -> T { return f(4) }\n'
        for source, expected in [
            (KEEP + 'fn f()->u8 { return keep(7) }', None),
            (ITER + 'fn make(comptime T:Type, x:T)->T where T: iter.Iterable { return x }\n'
             'fn f(){ let x:u8=make(2) }', 'E223'),
            (KEEP + 'fn f(){ mut a:u8=0 a=keep(7) }', None),
            (KEEP + 'fn f(){ let a:i64=1 let x:u8=keep(a) }', 'E103'),
            (KEEP + 'fn f(){ let x:u8=keep(i32, 7) }', 'E103'),
            (KEEP + 'fn f(){ let x:u8=keep(256) }', 'E103'),
            (apply + 'fn f(){ let x=apply(fn (n) { return 7 }) }', 'E360'),
            (apply + 'fn f(){ let x=apply(fn (n) { if n==0 {return false} return n }) }', 'E361'),
            (apply + 'fn f(){ let x=apply(fn (n) { if n==0 {return n} }) }', 'E105'),
            (apply + 'fn f(){ let x:u8=apply(fn (n){return n}) }', 'E103'),
            (apply + 'fn f(){ let x=apply(fn (n) { return n+1 }) }', None),
            (apply + 'fn f(){ let x=apply(fn (n) { return apply(fn (i) { return i+1 }) }) }', None),
        ]:
            with self.subTest(source=source):
                self.assertEqual(code(source), expected)

    def test_inference_conflict_points_to_both_arguments_or_returns(self):
        for source, primary, first, inferred in [
            ("""fn add(comptime T: Type, a: T, b: T) -> T { return a + b }
fn main() {
    let x: i64 = 1
    let y: i32 = 2
    print(add(x, y))
}
""", ("y", 5), ("x", 5), "T was inferred as i64"),
            ("""fn apply(comptime T: Type, f: ref fn(usize) -> T) -> T { return f(4) }
fn main() {
    let x = apply(fn (n) {
        if n == 0 { return false }
        return n
    })
}
""", ("return", 5), ("return", 4), "T was inferred as bool"),
        ]:
            with self.subTest(inferred=inferred):
                _, _, _, diagnostics = compile_source(source)
                conflict, = diagnostics
                self.assertEqual(conflict.code, "E361")
                self.assertEqual((conflict.token.text, conflict.token.line), primary)
                (note, token), = conflict.notes
                self.assertEqual((token.text, token.line), first)
                self.assertIn(inferred, note)
                if primary[0] == "return":
                    self.assertIn("one result type", conflict.hint)
                    self.assertIn("T = usize", conflict.hint)

    def test_prior_closure_specialization_preserves_inference_notes(self):
        source = """fn apply(comptime T: Type, cb: ref fn(i32) -> T) -> T { return cb(1) }
fn main() {
    let a = apply(fn (i) { return i })
    let b = apply(fn (n) {
        if n == 0 { return true }
        return n
    })
}
"""
        _, _, _, diagnostics = compile_source(source)
        conflict, = diagnostics
        self.assertEqual((conflict.code, conflict.token.line), ("E361", 6))
        (note, token), = conflict.notes
        self.assertEqual((token.line, token.text), (5, "return"))
        self.assertIn("T was inferred as bool", note)

    def test_nested_callback_conflict_identifies_the_inner_returns(self):
        source = """fn apply(comptime T: Type, cb: ref fn(i32) -> T) -> T { return cb(1) }
fn main() {
    let v = apply(fn (i) {
        return apply(fn (j) {
            if j == 0 { return true }
            return j
        })
    })
}
"""
        _, _, _, diagnostics = compile_source(source)
        conflict, = diagnostics
        self.assertEqual((conflict.code, conflict.token.line), ("E361", 6))
        (note, token), = conflict.notes
        self.assertEqual((token.line, token.text), (5, "return"))
        self.assertIn("T was inferred as bool", note)
        self.assertIn("T = i32", conflict.hint)

    def test_nested_probe_does_not_override_other_inference_evidence(self):
        prelude = """fn apply(comptime T: Type, cb: ref fn(i32) -> T) -> T { return cb(1) }
fn alternate(comptime T: Type, fn1: ref fn(i32) -> T, fn2: ref fn(i32) -> T) -> T { return fn1(1) }
"""
        inner = 'apply(fn (j) { if j == 0 { return true } return j })'
        for expr, expected in [
            # A different return or callback fixes T. Check the real body with that context.
            ('apply(fn (i) { if i == 0 { return ' + inner + ' } return i })', ['E103']),
            ('alternate(fn (i) { return ' + inner + ' }, fn (i) { return i })', ['E103']),
            # An unrelated failed local cannot explain a return with no type evidence.
            ('apply(fn (i) { let x = ' + inner + ' return 7 })', ['E360']),
            ('apply(fn (i) { return apply(fn (j) { return 1 }) })', ['E360']),
            ('apply(fn (i) { return apply(fn (j) { return j }) })', []),
        ]:
            with self.subTest(expr=expr):
                _, _, _, diagnostics = compile_source(prelude + 'fn main() { let v = ' + expr + ' }')
                self.assertEqual([d.code for d in diagnostics], expected)

    def test_conflicting_bindings_name_the_actual_sources(self):
        pair = 'type Pair(comptime A:Type, comptime B:Type){ a:A, b:B }\n'
        for source, subject, values, origins in [
            ('fn g(comptime T:Type, x:Pair(T,T)){}\n'
             'fn f(){ g(Pair(i32,u8){a:1,b:2}) }',
             'Argument x of g', ('Pair(i32, u8)', 'T would have to be both i32 and u8'), []),
            ('fn g(comptime T:Type, x:T)->Pair(T,T){return Pair(T,T){a:x,b:x}}\n'
             'fn f(){ let v:Pair(i32,u8)=g(1) }',
             'The expected result of g', ('Pair(i32, u8)', 'T would have to be both i32 and u8'), []),
            ('fn g(comptime T:Type, comptime U:Type, x:T, y:U)->Pair(T,U){return Pair(T,U){a:x,b:y}}\n'
             'fn f(){ let a:i64=1 let v:Pair(i32,u8)=g(a,1) }',
             'Argument x and the expected result of g', ('T = i64', 'T = i32'), ['a']),
        ]:
            with self.subTest(subject=subject):
                _, _, _, diagnostics = compile_source(pair + source)
                conflict, = diagnostics
                self.assertEqual(conflict.code, 'E361')
                self.assertTrue(conflict.message.startswith(subject), conflict.message)
                self.assertEqual([token.text for _, token in conflict.notes], origins)
                for value in values:
                    self.assertIn(value, conflict.hint)

    def test_partial_comptime_call_explains_both_arities(self):
        for template, arguments, explicit, inferred, counts, names in [
            (FIRST, 'first(u8, xs)', 'first(u8, 2, xs)', 'first(xs)', '3 arguments (1 with comptime inference)', 'T, N'),
            ('fn apply(comptime T: Type, comptime U: Type, x: T, f: ref fn(T) -> U) -> U { return f(x) }\n',
             'apply(i32, x, fn (n) { return n })', 'apply(i32, i32, x, fn (n) { return n })',
             'apply(x, fn (n) { return n })', '4 arguments (2 with comptime inference)', 'T, U'),
        ]:
            with self.subTest(arguments=arguments):
                source = template + 'fn main() { let xs = [2]u8 { 1, 2 } let x: i32 = 3 print(CALL) }'
                issue, = compile_source(source.replace("CALL", arguments))[3]
                self.assertEqual(issue.code, "E108")
                self.assertIn(counts, issue.message)
                self.assertIn(names, issue.hint)
                self.assertIn("omit them together", issue.hint)
                self.assertEqual([token.line for _, token in issue.notes], [1])
                for fixed in (explicit, inferred):
                    self.assertEqual(compile_source(source.replace("CALL", fixed))[3], [])

    def test_instance_checked_call_does_not_suggest_omitting_types(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'main.crk'
            path.write_text(FOR_MUT + 'fn main() { fill() }')
            issue, = compile_path(path)[2]
            self.assertEqual(issue.code, 'E108')
            self.assertNotIn('inference', issue.message)
            self.assertNotIn('omit', issue.hint)
            self.assertIn('C, c, z', issue.notes[0][0])

    def test_argument_count_marks_the_declaration_and_first_excess_argument(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'main.crk'
            lib = path.with_name('lib.crk')
            lib.write_text('pub fn add(left: i32, right: i32) -> i32 { return left + right }')
            for args in ('1', '1, 2, 3, 4'):
                path.write_text('import lib.{add}\nfn main() { print(add(' + args + ')) }')
                issue, = compile_path(path)[2]
                self.assertEqual((issue.code, issue.token.line), ('E108', 2))
                self.assertIn('add declared here with parameters left, right', issue.notes[0][0])
                self.assertEqual(Path(issue.notes[0][1].file).resolve(), lib.resolve())
                self.assertEqual([t.text for _, t in issue.notes[1:]], [] if args == '1' else ['3'])

    def test_rules(self):
        box = 'type Box(comptime U:Type) { value:U }\n'
        for source, want in [
            (KEEP + 'fn f(){ let a:i64=1 let b=keep(a) }', None),
            (KEEP + 'fn f(){ let b=keep(7) }', 'E360'),                       # G1.4
            (KEEP + 'fn f(){ let b=keep(-7) }', 'E360'),
            (FIRST + 'fn f(){ let b=first(u8, [2]u8 {1,2}) }', 'E108'),       # G1.1: all or none
            (FIRST + 'fn f(){ let b=first([2]u8 {1,2}) }', None),             # G1.5
            ('fn g(comptime N:usize, xs:[N+1]i32){}\nfn f(){ g([2]i32 {1,2}) }', 'E360'),
            ('fn g(comptime N:usize, xs:[N]i32, ys:[N+1]i32){}\nfn f(){ g([1]i32 {1}, [2]i32 {1,2}) }', None),
            ('fn g(comptime T:Type, a:T, b:T){}\nfn f(){ let a:i64=1 let b:u8=2 g(a,b) }', 'E361'),
            ('fn g(comptime T:Type, a:T, b:T){}\nfn f(){ let a:i64=1 g(a,2) g(3,a) }', None),
            ('fn g(comptime T:Type, n:usize)->usize{return n}\nfn f(){ let b=g(1) }', 'E360'),
            (box + 'fn g(comptime T:Type, b:Box(T))->T{return b.value}\nfn f(){ let b=g(Box(u8){value:1}) }', None),
            (box + 'fn g(comptime T:Type, b:Box(T), x:T){}\nfn f(){ let a:i64=1 g(Box(u8){value:1}, a) }', 'E361'),
            (KEEP + 'fn f(){ let xs=[2]u8 {1,2} let b=keep(xs) }', 'E360'),    # no spelling as an argument
            (FIRST + 'fn g(comptime T:Type, comptime N:usize, xs:[N]T)->T where N>=1 { return first(xs) }\n'
             'fn f(){ let b=g([2]u8 {1,2}) }', None),
            (FIRST + 'fn g(comptime T:Type, comptime N:usize, xs:[N]T)->T { return first(xs) }\n'
             'fn f(){ let b=g([2]u8 {1,2}) }', 'E182'),                       # where is still proven
            (ITER + 'fn f(){ let r=Ring{len:2} let b=last(r, -1) }', None),  # T.Item follows the inferred T
            (ITER + 'type Plain { len: u64 }\nfn f(){ let p=Plain{len:2} let b=last(p, -1) }', 'E223'),  # bounds hold
            (ITER + 'fn f(){ let r=Ring{len:2} let b=last(r, true) }', 'E103'),
            (FOR_MUT + 'fn f(){ let r=Cells{a:[2]i32 {1,2}} fill(mut r, 3) }', 'E360'),  # instance-checked: explicit only
            (FOR_MUT + 'fn f(){ mut r=Cells{a:[2]i32 {1,2}} fill(Cells, mut r, 3) }', None),
        ]:
            with self.subTest(source=source):
                self.assertEqual(code(source), want)

    def test_reject_fixtures_use_the_generics_block(self):
        fixtures = sorted(ROOT.glob('tests/reject/generic-inference-*.crk'))
        self.assertEqual(len(fixtures), 6)
        for path in fixtures:
            with self.subTest(path=path.name):
                expected = path.read_text().splitlines()[0].removeprefix('// expect: ').strip()
                self.assertIn(expected, {'E360', 'E361'})
                self.assertEqual(code(path.read_text()), expected)

    def test_explain_generics_prints_the_rewritten_calls(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'check', OMITTED, '--explain-generics'],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('generic-inference.crk:27: keep(i64, ...)', run.stdout)
        self.assertIn('generic-inference.crk:18: first(T, N, ...)', run.stdout)


if __name__ == '__main__':
    unittest.main()

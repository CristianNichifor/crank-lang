"""Non-capturing function values: parity on four backends and zero cost when unused."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.backends.shared.wasm_binary import Module, _read_uleb

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'examples' / 'function-values.crk'
EXPECTED = ['twice double 12', 'twice increment 5', 'stored 42', 'chosen 10', 'rechosen 18', 'check true false']


def section_ids(data):
    ids, position = [], 8
    while position < len(data):
        ids.append(data[position])
        size, position = _read_uleb(data, position + 1)
        position += size
    return ids


def direct_module(source):
    from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
    _, _, checker, diagnostics = compile_source(source)
    assert not diagnostics, [d.message for d in diagnostics]
    return DirectWasmBackend(checker).generate()[0]


class FunctionValueTests(unittest.TestCase):
    def test_four_backends_agree(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(EXAMPLE)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, EXPECTED)

    def test_slices_of_function_values(self):
        fixture = ROOT / 'tests' / 'pass' / 'function-values-in-slices.crk'
        expected = fixture.read_text(encoding='utf-8').splitlines()[0].removeprefix('// expect: ')
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(fixture)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], [expected])

    def test_a_call_through_a_reference_says_what_to_write(self):
        head = 'type P { f: fn(i32) -> i32 }\nfn dbl(x: i32) -> i32 { return x * 2 }\n'
        pick = 'fn pick(a: ref [1]fn(i32) -> i32) -> ref fn(i32) -> i32 { return ref a[0] }\n'
        main = 'fn main() { let a = [1]fn(i32) -> i32 { dbl } let b = [1]P { P { f: dbl } } LINE print(r(3)) }\n'
        for line in ('let r = pick(a)', 'let r = ref a[0]', 'let r = ref b[0].f'):
            with self.subTest(line=line):
                diagnostics = compile_source(head + pick + main.replace('LINE', line))[3]
                self.assertEqual([(d.code, d.message) for d in diagnostics],
                                 [('E101', 'r is a reference to a function value, and only the value can be called')])
        for source in (head + main.replace('LINE', 'let r = a[0]'), head + main.replace('LINE', 'let r = b[0].f'),
                       head + pick.replace('ref fn', 'fn').replace('ref a[0]', 'a[0]') + main.replace('LINE', 'let r = pick(a)')):
            with self.subTest(source=source): self.assertEqual(compile_source(source)[3], [])

    def test_a_parameter_named_like_a_function_of_another_module(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.frontend.modules import compile_path
        twice = 'import "project:lib"\nfn twice(x: i32) -> i32 { return x * 2 }\n'
        with tempfile.TemporaryDirectory() as folder:
            root, entry = Path(folder), Path(folder) / 'main.crk'
            (root / 'lib.crk').write_text('pub fn apply(step: fn(i32) -> i32, v: i32) -> i32 { return step(v) }\n')
            for step in ('fn step(a: i32, b: i32) -> i32 { return a + b }', 'fn step(a: mut i32) { a = 5 }',
                         'fn step(a: i32) -> i32 {\nprint(a)\nreturn a\n}',
                         'fn step(comptime T: Type, a: T) -> T { return a }'):
                entry.write_text(f'{twice}{step}\nfn main() {{ print(lib.apply(twice, 3)) }}\n')
                for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                    with self.subTest(step=step, backend=backend):
                        done = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(entry)],
                                              cwd=ROOT, capture_output=True, text=True)
                        self.assertEqual([line for line in done.stdout.splitlines() if not line.startswith('[')], ['6'], done.stderr)
            for step in ('extern "C" fn step(x: i32) -> i32;', 'extern "C" fn step(x: i32) -> i32 { return x }'):
                with self.subTest(step=step):
                    entry.write_text(f'{twice}{step}\nfn main() {{ print(lib.apply(twice, 3)) }}\n')
                    _, checker, diagnostics, _ = compile_path(entry)
                    self.assertEqual(diagnostics, [])
                    CBackend(checker).generate()

    def test_imported_record_calls_and_callee_evaluation_order(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / 'main.crk'
            entry.with_name('lib.crk').write_text('''pub type Point { x: i32, active: bool }

pub fn advance(p: Point) -> Point { return Point { x: p.x + 1, active: p.active } }

pub fn same(p: Point) -> Point { return p }
''')
            entry.write_text('''import "project:lib"

fn retarget(f: mut fn(i32) -> i32) -> i32 {
    f = same
    return 17
}

fn next(x: i32) -> i32 { return x + 1 }
fn same(x: i32) -> i32 { return x }

fn apply(f: fn(lib.Point) -> lib.Point, p: lib.Point) -> lib.Point { return f(f(p)) }

test "imported record arguments and independent results" {
    mut p = lib.Point { x: 40, active: true }
    let saved = apply(lib.same, p)
    p = apply(lib.advance, p)
    assert_equal(saved.x, 40)
    assert_equal(p.x, 42)
    assert(p.active)
}

test "select the caller's scalar function before an argument rebinds it" {
    mut f = next
    assert_equal(f(retarget(mut f)), 18)
    assert_equal(f(17), 17)
}
''')
            run = subprocess.run([sys.executable, 'crank', 'test', str(entry), '--backend', 'all'],
                                 cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_record_fields_exclude_tokens_and_nominal_scalars(self):
        for field in ('Id(i32)', 'task.Cancel', 'task.Executor', 'time.Clock', 'time.Instant', 'time.Duration'):
            for signature in ('fn(P)', 'fn() -> P'):
                with self.subTest(field=field, signature=signature):
                    source = f'type P {{ x: {field} }}\nfn probe(f: {signature}) {{}}\nfn main() {{}}\n'
                    self.assertEqual([d.code for d in compile_source(source)[3]], ['E711'])

    def test_record_signatures_do_not_extend_callback_or_borrow_rules(self):
        for signature, error in (('CFn(fn(P) -> P)', 'E215'), ('fn(ref P) -> P', 'E172'),
                                 ('fn(own fn(P) -> P) -> P', 'E711'), ('fn(P) -> own fn(P) -> P', 'E711')):
            with self.subTest(signature=signature):
                source = f'type P {{ x: i32 }}\nfn probe(f: {signature}) {{}}\nfn main() {{}}\n'
                self.assertEqual([d.code for d in compile_source(source)[3]], [error])

    def test_wasm_parameter_limit_counts_the_hidden_record_result(self):
        for count, result, errors in ((999, ' -> P', []), (1000, '', []), (1000, ' -> P', ['E711']), (1001, '', ['E711'])):
            with self.subTest(count=count, result=result):
                params = ', '.join(['P'] + ['i32'] * (count - 1))
                source = f'type P {{ x: i32 }}\nfn probe(f: fn({params}){result}) {{}}\nfn main() {{}}\n'
                self.assertEqual([d.code for d in compile_source(source)[3]], errors)

    def test_table_only_when_a_value_is_taken(self):
        plain = direct_module('fn add(x: i32) -> i32 { return x + 1 }\nexport fn run(x: i32) -> i32 { return add(x) }\n')
        self.assertNotIn(4, section_ids(plain))
        self.assertNotIn(9, section_ids(plain))
        valued = direct_module('fn add(x: i32) -> i32 { return x + 1 }\n'
                               'fn apply(f: fn(i32) -> i32, x: i32) -> i32 { return f(x) }\n'
                               'export extern "C" fn run(x: i32) -> i32 { return apply(add, x) }\n')
        self.assertIn(4, section_ids(valued))
        self.assertIn(9, section_ids(valued))

    def test_removed_functions_renumber_table(self):
        module = Module()
        first = module.declare_function(('i32',), 'i32')
        second = module.declare_function(('i32',), 'i32')
        for index in (first, second):
            module.define_function(index, (), b'\x20\x00')
        self.assertEqual(module.table_slot(second), 0)
        module.remove_functions({first})
        self.assertEqual(module.table_functions(), (0,))
        with self.assertRaises(ValueError):
            module.remove_functions({0})


if __name__ == '__main__':
    unittest.main()

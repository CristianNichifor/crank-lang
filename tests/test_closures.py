"""Closure literals, slice 1: four-backend parity, rejections and zero cost."""
from pathlib import Path
import subprocess
import sys
import unittest

from crank_lang.frontend.frontend import compile_source

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'examples' / 'closures.crk'
EXPECTED = ['each 3', 'each 6', 'each 9', 'each 12', 'each 15', 'kept 7', 'even 6', 'fold 171', 'none 15', 'mut 45 5', 'down 9', 'down 6', 'down 3', 'nest 9', 'forward 6']
REJECTS = {
    'closure-uncaptured.crk': 'E229',
    'closure-mut-capture.crk': 'E232',
    'closure-stored.crk': 'E233',
    'closure-signature.crk': 'E234',
    'closure-duplicate-capture.crk': 'E235',
    'closure-global-capture.crk': 'E235',
    'closure-generic-callee.crk': 'E233',
    'closure-short-mixed.crk': 'E002',
    'closure-short-count.crk': 'E234',
    'closure-short-undetermined.crk': 'E360',
    'closure-short-uncaptured.crk': 'E229',
    'closure-short-shadow.crk': 'E235',
    'closure-short-stored.crk': 'E233',
    'closure-short-result.crk': 'E103',
    'closure-short-no-return.crk': 'E105',
    'closure-short-ref-write.crk': 'E110',
    'closure-short-escaping-untyped.crk': 'E234',
    'closure-ref-then-grown.crk': 'E172',
    'closure-mut-then-lent.crk': 'E112',
}


class ClosureTests(unittest.TestCase):
    def test_four_backends_agree(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(EXAMPLE)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, EXPECTED)

    def test_captures_a_local_that_is_a_reference(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                         str(ROOT / 'tests' / 'pass' / 'closure-reference-local.crk')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['71', '67', '13', '7', '11', '5 7'])

    def test_two_literals_of_one_call_are_two_functions(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                         str(ROOT / 'tests' / 'pass' / 'closure-two-literals.crk')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], ['205'])

    def test_generated_names_leave_those_of_the_program_alone(self):
        fixture = ROOT / 'tests' / 'pass' / 'closure-names-of-the-program.crk'
        expected = fixture.read_text(encoding='utf-8').splitlines()[0].removeprefix('// expect: ')
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(fixture)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], [expected])

    def test_a_local_of_an_imported_template_named_like_the_function_passed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for local, expected in (('let helper = double', '1005'), ('let helper = 4', '1005')):
                use = 'helper(2)' if 'double' in local else 'helper'
                (root / 'lib.crk').write_text('fn double(x: i32) -> i32 { return x * 2 }\n'
                                              f'export fn apply(f: ref fn(i32) -> i32) -> i32 {{\n    {local}\n    return f(1) + {use}\n}}\n')
                (root / 'main.crk').write_text('import lib.{apply}\nfn helper(x: i32) -> i32 { return x + 1000 }\nfn main() { print(apply(helper)) }\n')
                with self.subTest(local=local):
                    result = subprocess.run([sys.executable, 'crank', 'run', str(root / 'main.crk')], cwd=ROOT, capture_output=True, text=True)
                    self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], [expected], result.stderr)

    def test_captures_are_read_in_the_order_of_the_arguments(self):
        fixture = ROOT / 'tests' / 'pass' / 'closure-captures-in-order.crk'
        expected = fixture.read_text(encoding='utf-8').splitlines()[0].removeprefix('// expect: ')
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(fixture)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], [expected])

    def test_a_report_calls_every_literal_a_closure(self):
        from crank_lang.semantics.host_uses import readable
        for name in ('closure3__main', 'closure3_1__main'): self.assertEqual(readable(name), 'closure')

    def test_aggregate_and_error_signatures(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                         str(ROOT / 'examples' / 'closures-values.crk')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['rich 46', 'bad -1'])

    def test_template_in_imported_module(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'lib.crk').write_text('export fn each(items: []i32, f: ref fn(i32)) { for x in items { f(x) } }\n')
            (root / 'main.crk').write_text('import lib.{each}\nfn main() {\n    let items = [2]i32{1, 2}\n'
                                           '    let k: i32 = 5\n    each(items[0..2], fn [copy k](x: i32) { print("mod", x * k) })\n}\n')
            result = subprocess.run([sys.executable, 'crank', 'run', str(root / 'main.crk')],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], ['mod 5', 'mod 10'])

    def test_rejections(self):
        for name, code in REJECTS.items():
            with self.subTest(name=name):
                _, _, _, diagnostics = compile_source((ROOT / 'tests' / 'reject' / name).read_text())
                self.assertEqual([d.code for d in diagnostics][:1], [code])

    def test_short_form_runs_on_four_backends(self):
        expected = {'closure-short.crk': ['1 2', '2 1', '3 3', '16', '5 8', '10', '10', '4 9', '60', '18', '-1', '7 8', '2'],
                    'closure-short-escaping.crk': ['11 10 -1', 'quiet 2', '5', '10']}
        for name, lines in expected.items():
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(name=name, backend=backend):
                    result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(ROOT / 'tests' / 'pass' / name)],
                                            cwd=ROOT, capture_output=True, text=True, check=True)
                    self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], lines)

    def test_short_form_emits_the_code_of_the_long_one(self):
        import tempfile
        from crank_lang.tooling.source_fixes import compile_text
        head = ('type Pair { x: i32, y: i32 }\n'
                'fn after(comptime T: Type, f: ref fn(T, ref Pair) -> T, value: T, pairs: []Pair) -> T { return f(value, ref pairs[0]) }\n'
                'fn before(comptime T: Type, value: T, f: ref fn(T) -> T) -> T { return f(value) }\n'
                'fn inner(comptime T: Type, value: T) -> T { return before(value, %s { return v }) }\n'
                'fn visit(n: i32, f: ref fn(i32)) { f(n) }\n'
                'fn main() {\n    let pairs = [1]Pair { Pair { x: 1, y: 2 } }\n    let start: i64 = 4\n    mut sum: i32 = 0\n'
                '    print(after(%s { return n + p.x as i64 }, start, pairs[0..1]), inner(start))\n'
                '    visit(3, %s { visit(a, %s { sum += a * b }) })\n    print(sum)\n}\n')
        long = head % ('fn [](v: T) -> T', 'fn [](n: i64, p: ref Pair) -> i64', 'fn [mut sum](a: i32)', 'fn [mut sum, copy a](b: i32)')
        short = head % ('fn (v)', 'fn (n, p)', 'fn [mut sum](a)', 'fn [mut sum, copy a](b)')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(long)
            one, other = compile_text(path, long), compile_text(path, short)
            self.assertEqual(one.direct, other.direct)
        self.assertEqual((one.fault, other.fault), (None, None))
        self.assertEqual(one.c, other.c)

    def test_short_form_messages(self):
        def fault(source):
            _, _, _, diagnostics = compile_source(source)
            return diagnostics[0]
        twice = 'fn twice(comptime T: Type, %s) -> T { return f(value) }\nfn main() { print(twice(%s)) }\n'
        for params, args in (('value: T, f: ref fn(T) -> T', '4, fn (n) { return n }'), ('f: ref fn(T) -> T, value: T', 'fn (n) { return n }, 4')):
            with self.subTest(params=params):
                found = fault(twice % (params, args))
                self.assertEqual(found.code, 'E360')
                self.assertIn('The closure for f of twice must write its parameter types: no other argument gives T', found.message)
        found = fault('fn run(n: i32, f: ref fn(i32)) { f(n) }\n'
                      'fn main() { let a: i32 = 1 let b: i32 = 2 run(3, fn [ref a](x) { print(a + b + x) }) }\n')
        self.assertEqual(found.code, 'E229')
        self.assertIn('[copy b]: fn [ref a, copy b](x) { ... }', found.hint)
        found = fault('fn run(f: ref fn(i32, i32)) { f(1, 2) }\nfn main() { run(fn (a, b: i32) { print(a + b) }) }\n')
        self.assertEqual((found.code, found.token.text), ('E002', 'a'))

    def test_errors_in_a_short_form_leave_other_declarations_checked(self):
        _, _, _, diagnostics = compile_source('fn run(f: ref fn(i32)) { f(1) }\nfn a() { let f = fn }\nfn main() { let y: i32 = true }\n')
        self.assertEqual([d.code for d in diagnostics], ['E101', 'E103'])

    def test_short_form_takes_types_of_another_module(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'lib.crk').write_text('pub type Cell { n: i32 }\n'
                                          'export fn each(f: ref fn(ref Cell) -> i32) -> i32 { let cells = [1]Cell { Cell { n: 4 } } return f(ref cells[0]) }\n')
            (root / 'main.crk').write_text('import lib.{each}\nfn main() { print(each(fn (cell) { return cell.n + 1 })) }\n')
            result = subprocess.run([sys.executable, 'crank', 'run', str(root / 'main.crk')],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], ['5'])

    def test_literal_becomes_direct_calls(self):
        _, _, checker, diagnostics = compile_source(
            'fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 { return f(x) }\n'
            'export extern "C" fn run(x: i32) -> i32 { let k: i32 = 2\n return apply(x, fn [copy k](y: i32) -> i32 { return y * k }) }\n')
        self.assertEqual(diagnostics, [])
        names = [n.value for n in checker.program.children if n.kind == 'fn']
        self.assertNotIn('apply', names)
        self.assertIn('apply__closure1', names)
        self.assertIn('closure1__run', names)
        spec = checker.functions['apply__closure1']
        self.assertEqual([p.value for p in spec.attrs['params']], ['x', 'f__k'])
        self.assertFalse(any(node.attrs.get('indirect') for node in _calls(spec.children)))

    def test_mut_capture_rules(self):
        cases = {
            'fn each(xs: []i32, f: ref fn(i32)) { for x in xs { f(x) } }\n'
            'fn main() { let items = [2]i32{1, 2}\n let t: i32 = 0\n each(items[0..2], fn [mut t](x: i32) { t += x }) }\n': 'immutable',
            'fn fill(xs: mut [2]i32, f: ref fn(i32)) { f(xs[0]) }\n'
            'fn main() { mut items = [2]i32{1, 2}\n fill(mut items, fn [mut items](x: i32) { items[1] = x }) }\n': 'E112',
        }
        for source, expected in cases.items():
            with self.subTest(expected=expected):
                _, _, _, diagnostics = compile_source(source)
                self.assertTrue(diagnostics)
                if expected.startswith('E'):
                    self.assertEqual(diagnostics[0].code, expected)

    def test_closure_uses_types_of_another_module(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'shapes.crk').write_text('pub type Point {\n    x: i32\n    y: i32\n}\n')
            (root / 'lib.crk').write_text(
                'import shapes.{Point}\ntype Pair {\n    a: i32\n    b: i32\n}\n'
                'fn first(ps: []Pair, f: ref fn(Pair) -> Point) -> i32 {\n    mut s: i32 = 0\n'
                '    for p in ps { s = s + f(p).x }\n    return s\n}\n'
                'export extern "C" fn total() -> i32 {\n    let ps = [2]Pair{Pair{a: 1, b: 2}, Pair{a: 3, b: 4}}\n    let k: i32 = 2\n'
                '    return first(ps[0..2], fn [copy k](p: Pair) -> Point { return Point{x: p.a * k, y: p.b} })\n}\n')
            (root / 'main.crk').write_text('import lib.{total}\nfn main() {\n    print("total", total())\n}\n')
            result = subprocess.run([sys.executable, 'crank', 'run', str(root / 'main.crk')],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], ['total 8'])

    def test_generic_template_specialises_per_literal_and_type(self):
        source = ('fn each(comptime T: Type, items: []T, f: ref fn(T)) { for x in items { f(x) } }\n'
                  'fn walk(comptime T: Type, items: []T, f: ref fn(T)) { each(T, items, f) }\n'
                  'fn main() {\n    let items = [3]i32{1, 2, 3}\n    let wide = [2]i64{10, 20}\n    let k: i32 = 2\n'
                  '    each(i32, items[0..3], fn [copy k](x: i32) { print("g", x * k) })\n'
                  '    each(i64, wide[0..2], fn [copy k](x: i64) { print("w", x * k as i64) })\n'
                  '    walk(i32, items[0..2], fn [](x: i32) { print("p", x) })\n}\n')
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        specs = [n for n in checker.program.children if n.kind == 'fn' and '__closure' in n.value]
        self.assertTrue(specs)
        self.assertFalse(any(p.attrs['comptime'] for spec in specs for p in spec.attrs['params']))
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source)
            result = subprocess.run([sys.executable, 'crank', 'run', str(path)],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')],
                         ['g 2', 'g 4', 'g 6', 'w 20', 'w 40', 'p 1', 'p 2'])

    def test_generic_host_is_copied_per_type(self):
        source = ('fn each(comptime T: Type, items: []T, f: ref fn(T)) { for x in items { f(x) } }\n'
                  'fn sum(comptime T: Type, items: []T, init: T) -> T {\n    mut acc: T = init\n'
                  '    each(T, items, fn [mut acc](x: T) { acc = acc + x })\n    return acc\n}\n'
                  'fn show(x: i32) { print("s", x) }\n'
                  'fn show_all(comptime T: Type, items: []T) { each(T, items, show) }\n'
                  'fn outer(comptime T: Type, items: []T) { show_all(T, items) }\n'
                  'fn main() {\n    let items = [2]i32{4, 5}\n    print("sum", sum(i32, items[0..2], 0))\n'
                  '    outer(i32, items[0..2])\n}\n')
        _, _, _, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source)
            result = subprocess.run([sys.executable, 'crank', 'run', str(path)],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')],
                         ['sum 9', 's 4', 's 5'])
        _, _, _, diagnostics = compile_source(source.replace('[2]i32{4, 5}', '[2]i64{4, 5}').replace('(i32,', '(i64,')
                                              .replace('items[0..2], 0)', 'items[0..2], 0 as i64)'))
        self.assertEqual([(d.code, d.message) for d in diagnostics], [('E234', 'show has type fn(i32), expected fn(i64)')])
        self.assertEqual(diagnostics[0].hint, 'In the copy of show_all for T = i64.')

    def test_generic_template_in_imported_module(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'lib.crk').write_text(
                'export fn each(comptime T: Type, items: []T, f: ref fn(T)) { for x in items { f(x) } }\n'
                'export fn total(comptime T: Type, items: []T, init: T) -> T {\n    mut acc: T = init\n'
                '    each(T, items, fn [mut acc](x: T) { acc = acc + x })\n    return acc\n}\n')
            (root / 'main.crk').write_text(
                'import lib.{each, total}\nfn main() {\n    let items = [2]i32{1, 2}\n    let k: i32 = 5\n'
                '    each(i32, items[0..2], fn [copy k](x: i32) { print("mod", x * k) })\n'
                '    print("total", total(i32, items[0..2], 0))\n}\n')
            result = subprocess.run([sys.executable, 'crank', 'run', str(root / 'main.crk')],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')],
                         ['mod 5', 'mod 10', 'total 3'])

    def test_generic_template_takes_record_and_generic_data_types(self):
        source = ('type Point { x: i32 }\ntype Box(comptime T: Type) { value: T }\n'
                  'fn identity(comptime T: Type, value: T) -> T { return value }\n'
                  'fn each(comptime T: Type, items: []T, f: ref fn(T)) { for x in items { f(identity(T, x)) } }\n'
                  'fn main() {\n    let ps = [2]Point{Point{x: 1}, Point{x: 2}}\n'
                  '    let bs = [2]Box(i32){Box(i32){value: 7}, Box(i32){value: 8}}\n    let k: i32 = 3\n'
                  '    each(Point, ps[0..2], fn [copy k](p: Point) { print("pt", p.x * k) })\n'
                  '    each(Box(i32), bs[0..2], fn [copy k](b: Box(i32)) { print("box", b.value * k) })\n}\n')
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source)
            result = subprocess.run([sys.executable, 'crank', 'run', str(path)],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')],
                         ['pt 3', 'pt 6', 'box 21', 'box 24'])

    def test_specialised_diagnostics_use_user_names(self):
        _, _, _, diagnostics = compile_source(
            'fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 {\n    let y: bool = f(x)\n    return 0\n}\n'
            'fn main() {\n    let k: i32 = 2\n    print(apply(1, fn [copy k](x: i32) -> i32 { return x * k }))\n}\n')
        self.assertEqual([d.code for d in diagnostics], ['E103'])
        _, _, _, diagnostics = compile_source(
            'fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 { return f(x) }\n'
            'fn main() {\n    let k: i32 = 2\n    print(apply(1, fn [copy k](x: i32) -> i32 { if x > 0 { return x * k } }))\n}\n')
        self.assertEqual([d.message for d in diagnostics], ['Function closure in main may finish without returning i32'])
        self.assertFalse(any('__' in d.message for d in diagnostics))

    def test_ref_capture_keeps_overlap_rule(self):
        _, _, _, diagnostics = compile_source(
            'fn bump(n: mut i32, f: ref fn() -> i32) { n = f() }\n'
            'fn main() { mut n: i32 = 1\n bump(mut n, fn [ref n]() -> i32 { return n + 1 }) }\n')
        self.assertEqual([d.code for d in diagnostics], ['E112'])


def _calls(nodes):
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if not hasattr(node, 'kind'):
            continue
        if node.kind == 'call':
            yield node
        stack.extend(node.children)
        for value in node.attrs.values():
            if isinstance(value, list): stack.extend(value)
            elif hasattr(value, 'kind'): stack.append(value)


if __name__ == '__main__':
    unittest.main()

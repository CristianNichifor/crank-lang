"""Closure literals, slice 1: four-backend parity, rejections and zero cost."""
from pathlib import Path
import subprocess
import sys
import unittest

from frontend import compile_source

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'examples' / 'closures.uni'
EXPECTED = ['each 3', 'each 6', 'each 9', 'each 12', 'each 15', 'kept 7', 'even 6', 'fold 171', 'none 15', 'mut 45 5', 'down 9', 'down 6', 'down 3', 'nest 9', 'forward 6']
REJECTS = {
    'closure-uncaptured.uni': 'E229',
    'closure-mut-capture.uni': 'E232',
    'closure-stored.uni': 'E233',
    'closure-signature.uni': 'E234',
    'closure-duplicate-capture.uni': 'E235',
    'closure-global-capture.uni': 'E235',
    'closure-generic-callee.uni': 'E233',
}


class ClosureTests(unittest.TestCase):
    def test_four_backends_agree(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'uni.py', 'run', '--backend', backend, str(EXAMPLE)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, EXPECTED)

    def test_aggregate_and_error_signatures(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'uni.py', 'run', '--backend', backend,
                                         str(ROOT / 'examples' / 'closures-values.uni')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['rich 46', 'bad -1'])

    def test_template_in_imported_module(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'lib.uni').write_text('export fn each(items: []i32, f: ref fn(i32)) { for x in items { f(x) } }\n')
            (root / 'main.uni').write_text('import lib.{each}\nfn main() {\n    let items = [2]i32{1, 2}\n'
                                           '    let k: i32 = 5\n    each(items[0..2], fn [copy k](x: i32) { print("mod", x * k) })\n}\n')
            result = subprocess.run([sys.executable, 'uni.py', 'run', str(root / 'main.uni')],
                                    cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], ['mod 5', 'mod 10'])

    def test_rejections(self):
        for name, code in REJECTS.items():
            with self.subTest(name=name):
                _, _, _, diagnostics = compile_source((ROOT / 'tests' / 'reject' / name).read_text())
                self.assertEqual([d.code for d in diagnostics][:1], [code])

    def test_literal_becomes_direct_calls(self):
        _, _, checker, diagnostics = compile_source(
            'fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 { return f(x) }\n'
            'export fn run(x: i32) -> i32 { let k: i32 = 2\n return apply(x, fn [copy k](y: i32) -> i32 { return y * k }) }\n')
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
            (root / 'shapes.uni').write_text('export type Point {\n    x: i32\n    y: i32\n}\n')
            (root / 'lib.uni').write_text(
                'import shapes.{Point}\ntype Pair {\n    a: i32\n    b: i32\n}\n'
                'fn first(ps: []Pair, f: ref fn(Pair) -> Point) -> i32 {\n    mut s: i32 = 0\n'
                '    for p in ps { s = s + f(p).x }\n    return s\n}\n'
                'export fn total() -> i32 {\n    let ps = [2]Pair{Pair{a: 1, b: 2}, Pair{a: 3, b: 4}}\n    let k: i32 = 2\n'
                '    return first(ps[0..2], fn [copy k](p: Pair) -> Point { return Point{x: p.a * k, y: p.b} })\n}\n')
            (root / 'main.uni').write_text('import lib.{total}\nfn main() {\n    print("total", total())\n}\n')
            result = subprocess.run([sys.executable, 'uni.py', 'run', str(root / 'main.uni')],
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
            path = Path(folder) / 'main.uni'
            path.write_text(source)
            result = subprocess.run([sys.executable, 'uni.py', 'run', str(path)],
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
            path = Path(folder) / 'main.uni'
            path.write_text(source)
            result = subprocess.run([sys.executable, 'uni.py', 'run', str(path)],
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
            (root / 'lib.uni').write_text(
                'export fn each(comptime T: Type, items: []T, f: ref fn(T)) { for x in items { f(x) } }\n'
                'export fn total(comptime T: Type, items: []T, init: T) -> T {\n    mut acc: T = init\n'
                '    each(T, items, fn [mut acc](x: T) { acc = acc + x })\n    return acc\n}\n')
            (root / 'main.uni').write_text(
                'import lib.{each, total}\nfn main() {\n    let items = [2]i32{1, 2}\n    let k: i32 = 5\n'
                '    each(i32, items[0..2], fn [copy k](x: i32) { print("mod", x * k) })\n'
                '    print("total", total(i32, items[0..2], 0))\n}\n')
            result = subprocess.run([sys.executable, 'uni.py', 'run', str(root / 'main.uni')],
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
            path = Path(folder) / 'main.uni'
            path.write_text(source)
            result = subprocess.run([sys.executable, 'uni.py', 'run', str(path)],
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

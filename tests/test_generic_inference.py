"""G1: comptime arguments inferred from runtime argument types, rewritten to the explicit form."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

import frontend
from frontend import Fault, compile_source
from ir import lower
from modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
OMITTED = ROOT / 'tests/pass/generic-inference.uni'
EXPLICIT = ROOT / 'tests/fixtures/generic_inference/explicit.uni'
POSITIONS = {'line', 'column', 'start', 'end', 'file'}
KEEP = 'fn keep(comptime T:Type, x:T)->T { return x }\n'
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
        want = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', EXPLICIT],
                              capture_output=True, timeout=120).stdout
        self.assertEqual(want.split(), b'5 7 4 7 8 9 42 8 42 11 4'.split())
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', OMITTED, '--backend', backend],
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
        paths = sorted([*ROOT.glob('examples/*.uni'), *ROOT.glob('tests/pass/*.uni')])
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
        self.assertGreater(stripped, 100)
        self.assertGreater(programs, 10)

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
        ]:
            with self.subTest(source=source):
                self.assertEqual(code(source), want)

    def test_reject_fixtures_use_the_generics_block(self):
        fixtures = sorted(ROOT.glob('tests/reject/generic-inference-*.uni'))
        self.assertEqual(len(fixtures), 6)
        for path in fixtures:
            with self.subTest(path=path.name):
                expected = path.read_text().splitlines()[0].removeprefix('// expect: ').strip()
                self.assertIn(expected, {'E360', 'E361'})
                self.assertEqual(code(path.read_text()), expected)

    def test_explain_generics_prints_the_rewritten_calls(self):
        run = subprocess.run([sys.executable, ROOT / 'uni.py', 'check', OMITTED, '--explain-generics'],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('generic-inference.uni:27: keep(i64, ...)', run.stdout)
        self.assertIn('generic-inference.uni:18: first(T, N, ...)', run.stdout)


if __name__ == '__main__':
    unittest.main()

"""Escaping closures: four-backend parity, environment drop and rejections."""
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from crank_lang.frontend import closures_escaping
from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.closures_escaping import nodes as _nodes

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = {
    'closures-escaping.crk': ['add3 7', 'times 40', 'applied 8', 'result 23'],
    'closures-escaping-move.crk': ['live 3', 'sum 12', 'after 0'],
    'closures-escaping-fields.crk': ['consume 101', 'field 93', 'id 1', 'live 0'],
    'closures-escaping-nested.crk': ['say 9 1', 'ok 8', 'live 0'],
    'closures-escaping-views.crk': ['total 9'],
    'closures-escaping-exhausted.crk': ['small -1 large 3'],
    'closures-escaping-callbacks.crk': ['total 52'],
    'closures-escaping-owned-callbacks.crk': ['live 0', 'total 42', 'after 0'],
    'closures-escaping-dispatch.crk': ['one 9', 'chosen 23', 'total 22', 'result 22'],
}
REJECTS = {
    'closure-escaping-no-allocator.crk': 'E233',
    'closure-escaping-not-arena.crk': 'E231',
    'closure-escaping-ref-capture.crk': 'E232',
    'closure-escaping-copy-owner.crk': 'E232',
    'closure-escaping-uncaptured.crk': 'E229',
    'closure-escaping-mismatch.crk': 'E103',
    'closure-escaping-use-after-move.crk': 'E160',
    'closure-escaping-after-reset.crk': 'E230',
    'closure-escaping-copy.crk': 'E160',
    'closure-escaping-self-signature.crk': 'E232',
    'closure-escaping-returned-after-reset.crk': 'E230',
    'closure-escaping-reset-in-loop.crk': 'E230',
    'closure-env-pointer-type.crk': 'E236',
    'closure-escaping-type-parameter.crk': 'E233',
    'closure-escaping-size-parameter.crk': 'E233',
    'closure-assigned-after-reset.crk': 'E230',
    'closure-captured-after-reset.crk': 'E230',
    'closure-kept-past-block.crk': 'E230',
    'closure-moved-through-call.crk': 'E230',
    'closure-pushed-past-block.crk': 'E230',
    'closure-put-after-reset.crk': 'E230',
    'closure-put-past-block.crk': 'E230',
    'closure-reset-between-spawns.crk': 'E230',
    'closure-reset-in-branch.crk': 'E230',
    'closure-returned-in-capture.crk': 'E230',
    'closure-returned-in-record.crk': 'E230',
    'closure-returned-past-arena.crk': 'E230',
    'closure-returned-past-array.crk': 'E230',
    'closure-stored-past-function.crk': 'E230',
    'closure-in-array-after-reset.crk': 'E230',
    'closure-in-buffer-after-reset.crk': 'E230',
    'closure-in-buffer-element.crk': 'E130',
    'closure-in-field-after-reset.crk': 'E230',
    'closure-in-field-mismatch.crk': 'E103',
    'closure-in-field-reset-in-loop.crk': 'E230',
    'closure-in-field-uncaptured.crk': 'E229',
    'closure-in-generic-argument.crk': 'E130',
    'closure-in-generic-data.crk': 'E130',
    'closure-in-payload-after-reset.crk': 'E230',
    'closure-in-shorthand.crk': 'E160',
    'closure-passed-after-reset.crk': 'E230',
    'closure-uncaptured-in-field.crk': 'E229',
}


class EscapingClosureTests(unittest.TestCase):
    def test_only_programs_that_name_escaping_closures_are_searched(self):
        from crank_lang.frontend import frontend
        plain = 'fn main() { print(1) }'
        created = ('import "base:mem"\n\nerror Error { include mem.Error, include mem.ArenaError }\n\nfn run() -> Error!i32 { mut heap = system_allocator() mut space = try arena(mut heap, 256)\n'
                   'let f = try closure_in(mut space, fn [](x: i32) -> i32 { return x })\nreturn f(1) }')
        named = 'type Handler { run: own fn(i32) -> i32 }\nfn main() { print(1) }'
        for source, searched in ((plain, False), (created, True), (named, True)):
            with self.subTest(source=source), mock.patch.object(frontend, '_ESCAPING_PARSED', [False]), \
                    mock.patch('crank_lang.frontend.closures_escaping.uses_escaping', wraps=closures_escaping.uses_escaping) as search:
                *_, diagnostics = compile_source(source)
                self.assertEqual(diagnostics, [])
                self.assertEqual(search.called, searched)

    def test_four_backends_agree(self):
        for name, expected in EXAMPLES.items():
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(example=name, backend=backend):
                    result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                             str(ROOT / 'examples' / name)],
                                            cwd=ROOT, capture_output=True, text=True, check=True)
                    lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                    self.assertEqual(lines, expected)

    def test_owned_parameters_and_captures_of_any_name(self):
        fixture = ROOT / 'tests' / 'pass' / 'closure-escaping-owned-parameters.crk'
        expected = fixture.read_text(encoding='utf-8').splitlines()[0].removeprefix('// expect: ')
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(fixture)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], [expected])

    def test_generic_data_is_captured_in_both_forms(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                         str(ROOT / 'tests' / 'pass' / 'closure-generic-captures.crk')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['copied 4 14 3', 'option 6', 'nested 31', 'field 42', 'constant 5 6',
                                         'moved 30', 'plain 27 6 1', 'live 0'])

    def test_creation_in_every_place(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                         str(ROOT / 'tests' / 'pass' / 'closure-in-places.crk')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['field 6', 'typed 7', 'nested 2', 'payload 5', 'named 6', 'array 31', 'buffer 400',
                                         'option -5', 'generic 12', 'owning 4 -3', 'inside 16 15', 'live 0'])

    def test_a_signature_that_is_called_but_never_created(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                         str(ROOT / 'tests' / 'pass' / 'closure-never-created.crk')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['doubled 8', 'live 0'])

    def test_a_fault_in_generated_code_is_at_the_closure_in_of_the_source(self):
        from crank_lang.frontend.modules import compile_path
        for name in ('view-result-closure.crk', 'nested-view-closure.crk'):
            with self.subTest(name=name):
                path = ROOT / 'tests' / 'reject' / name
                lines = path.read_text().splitlines()
                line = next(i for i, text in enumerate(lines, 1) if 'closure_in(' in text)
                _, _, diagnostics, _ = compile_path(path)
                self.assertEqual({(d.token.file, d.token.line, d.token.col) for d in diagnostics},
                                 {(str(path), line, lines[line - 1].index('closure_in(') + 1)})

    def test_only_a_called_signature_gets_a_dispatcher(self):
        for body, made in (('return x(1)', ['closure_call_0']), ('return 1', [])):
            _, _, checker, diagnostics = compile_source(
                f'fn call(x: own fn(i32) -> i32) -> i32 {{ {body} }}\nfn main() -> i32 {{ return 0 }}\n')
            self.assertEqual(diagnostics, [])
            self.assertEqual([n.value for n in checker.program.children if n.value.startswith('closure_call_')], made)

    def test_closure_from_another_module(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend,
                                         str(ROOT / 'tests' / 'closures-escaping-module' / 'main.crk')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['add 7'])

    def test_rejections(self):
        for name, code in REJECTS.items():
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, 'crank', 'check', str(ROOT / 'tests' / 'reject' / name)],
                                        cwd=ROOT, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'error[{code}]', result.stdout + result.stderr)

    def test_own_fn_lowers_to_enum_and_direct_calls(self):
        _, _, checker, diagnostics = compile_source(
            (ROOT / 'examples' / 'closures-escaping.crk').read_text())
        self.assertEqual(diagnostics, [])
        names = {n.value for n in checker.program.children}
        self.assertIn('ClosureFn_0', names)
        self.assertIn('closure_call_0', names)
        self.assertIn('closure_make_0', names)
        self.assertIn('closure_body_1', names)

    def test_sites_with_known_literals_call_them_directly(self):
        _, _, checker, diagnostics = compile_source(
            (ROOT / 'examples' / 'closures-escaping-dispatch.crk').read_text())
        self.assertEqual(diagnostics, [])
        names = {n.value for n in checker.program.children}
        partial = sorted(name for name in names if name.startswith('closure_call_0_only_'))
        # one literal reaches 'one', two reach 'chosen'; apply's parameter sees all six.
        self.assertEqual([len(name.split('_only_')[1].split('_')) for name in partial], [1, 2])
        self.assertIn('closure_call_0', names)

    def test_environment_lives_in_the_arena(self):
        _, _, checker, diagnostics = compile_source(
            (ROOT / 'examples' / 'closures-escaping.crk').read_text())
        self.assertEqual(diagnostics, [])
        maker = next(n for n in checker.program.children if n.value == 'closure_make_0')
        reserves = [m for m in _nodes([maker]) if m.kind == 'call' and m.children[0].kind == 'name'
                    and m.children[0].value == 'buffer.reserve']
        self.assertEqual(len(reserves), 1)
        self.assertTrue(reserves[0].children[1].value.startswith('ClosureEnv_'))

    def test_scalar_signature_is_code_and_environment_words(self):
        _, _, checker, diagnostics = compile_source(
            (ROOT / 'benchmarks' / 'closures-escaping' / 'dispatch.crk').read_text())
        self.assertEqual(diagnostics, [])
        declarations = {n.value: n for n in checker.program.children}
        self.assertNotEqual(declarations['ClosureFn_0'].kind, 'enum')
        self.assertIn('closure_entry_0', declarations)
        indirect = [m for m in _nodes([declarations['closure_call_0']])
                    if m.kind == 'call' and m.attrs.get('indirect')]
        self.assertEqual(len(indirect), 1)

    def test_owning_capture_keeps_the_enum(self):
        _, _, checker, diagnostics = compile_source(
            (ROOT / 'examples' / 'closures-escaping-move.crk').read_text())
        self.assertEqual(diagnostics, [])
        declarations = {n.value: n for n in checker.program.children}
        self.assertEqual(declarations['ClosureFn_0'].kind, 'enum')

    def test_programs_without_closures_check_once(self):
        _, _, checker, diagnostics = compile_source('fn main() { print(1) }\n')
        self.assertEqual(diagnostics, [])
        self.assertFalse(getattr(checker, 'escaping_done', False))


class DiagnosticPlaceTests(unittest.TestCase):
    def test_a_fault_without_a_place_stays_without_one(self):
        from crank_lang.frontend.frontend import Diagnostic
        self.assertIsNone(Diagnostic("E100", "no place", None, notes=(("nor here", None),)).token)


if __name__ == '__main__':
    unittest.main()

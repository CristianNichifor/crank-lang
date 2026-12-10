"""Escaping closures: four-backend parity, environment drop and rejections."""
from pathlib import Path
import subprocess
import sys
import unittest

from frontend import compile_source

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = {
    'closures-escaping.uni': ['add3 7', 'times 40', 'applied 8', 'result 23'],
    'closures-escaping-move.uni': ['live 3', 'sum 12', 'after 0'],
    'closures-escaping-fields.uni': ['consume 101', 'field 93', 'id 1', 'live 0'],
    'closures-escaping-nested.uni': ['say 9 1', 'ok 8', 'live 0'],
    'closures-escaping-views.uni': ['total 9'],
    'closures-escaping-exhausted.uni': ['small -1 large 3'],
    'closures-escaping-callbacks.uni': ['total 52'],
    'closures-escaping-owned-callbacks.uni': ['live 0', 'total 42', 'after 0'],
}
REJECTS = {
    'closure-escaping-no-allocator.uni': 'E233',
    'closure-escaping-not-arena.uni': 'E231',
    'closure-escaping-ref-capture.uni': 'E232',
    'closure-escaping-copy-owner.uni': 'E232',
    'closure-escaping-uncaptured.uni': 'E229',
    'closure-escaping-mismatch.uni': 'E103',
    'closure-escaping-use-after-move.uni': 'E160',
    'closure-escaping-after-reset.uni': 'E230',
    'closure-escaping-copy.uni': 'E160',
    'closure-escaping-self-signature.uni': 'E232',
    'closure-escaping-returned-after-reset.uni': 'E230',
}


class EscapingClosureTests(unittest.TestCase):
    def test_four_backends_agree(self):
        for name, expected in EXAMPLES.items():
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(example=name, backend=backend):
                    result = subprocess.run([sys.executable, 'uni.py', 'run', '--backend', backend,
                                             str(ROOT / 'examples' / name)],
                                            cwd=ROOT, capture_output=True, text=True, check=True)
                    lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                    self.assertEqual(lines, expected)

    def test_closure_from_another_module(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'uni.py', 'run', '--backend', backend,
                                         str(ROOT / 'tests' / 'closures-escaping-module' / 'main.uni')],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                lines = [line for line in result.stdout.splitlines() if not line.startswith('[')]
                self.assertEqual(lines, ['add 7'])

    def test_rejections(self):
        for name, code in REJECTS.items():
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, 'uni.py', 'check', str(ROOT / 'tests' / 'reject' / name)],
                                        cwd=ROOT, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'error[{code}]', result.stdout + result.stderr)

    def test_own_fn_lowers_to_enum_and_direct_calls(self):
        _, _, checker, diagnostics = compile_source(
            (ROOT / 'examples' / 'closures-escaping.uni').read_text())
        self.assertEqual(diagnostics, [])
        names = {n.value for n in checker.program.children}
        self.assertIn('ClosureFn_0', names)
        self.assertIn('closure_call_0', names)
        self.assertIn('closure_make_0', names)
        self.assertIn('closure_body_1', names)

    def test_programs_without_closures_check_once(self):
        _, _, checker, diagnostics = compile_source('fn main() { print(1) }\n')
        self.assertEqual(diagnostics, [])
        self.assertFalse(getattr(checker, 'escaping_done', False))


if __name__ == '__main__':
    unittest.main()

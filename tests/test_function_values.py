"""Non-capturing function values: parity on four backends and zero cost when unused."""
from pathlib import Path
import subprocess
import sys
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.backends.direct_wasm.wasm_binary import Module, _read_uleb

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

    def test_a_parameter_named_like_a_function_of_another_module(self):
        import tempfile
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

"""The base of an index or a range is read before the index expressions (crank_lang/ir/captured_bases.py)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class CapturedBaseTests(unittest.TestCase):
    def test_every_backend_reads_the_base_first(self):
        fixture = ROOT / 'tests' / 'pass' / 'index-base-first.crk'
        expected = fixture.read_text(encoding='utf-8').splitlines()[0].removeprefix('// expect: ')
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, 'crank', 'run', '--backend', backend, str(fixture)],
                                        cwd=ROOT, capture_output=True, text=True, check=True)
                self.assertEqual([line for line in result.stdout.splitlines() if not line.startswith('[')], [expected])

    def test_only_a_replaced_view_is_captured(self):
        from crank_lang.frontend.error_handlers import nodes_of
        from crank_lang.frontend.modules import compile_path
        from crank_lang.ir.ir import lower
        source = '''type Bits { data: []u8, at: usize }
fn at(b: ref Bits) -> usize { return b.at }
fn next(b: mut Bits) -> usize { b.at += 1 return 0 }
fn plain(b: ref Bits, n: usize) -> u8 { return b.data[at(b)] + b.data[n + 1..][0..1][0] }
fn other(b: ref Bits, c: mut Bits) -> u8 { return b.data[next(mut c)] }
fn changed() -> u8 {
    mut b = Bits { data: "abc", at: 0 }
    return b.data[next(mut b)]
}
fn main() {}
'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source, encoding='utf-8')
            _, checker, diagnostics, _ = compile_path(path)
        self.assertEqual(diagnostics, [])
        functions = lower(checker).functions
        captured = {name for name, function in functions.items() if any(node.attrs.get('base_first') for node in nodes_of(function))}
        self.assertEqual(captured, {'changed'})


if __name__ == '__main__':
    unittest.main()

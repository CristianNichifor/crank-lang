import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from backend_layouts import BackendLayouts
from frontend import Ty

FIXTURES = {'typed-errors.uni': b'42\n-1\n-3\n0\n',
            'typed-errors-stored.uni': b'1\n2\n3\n0\n1000000000006\n7\n4\n99\n98\n2\n3\n'}
TWINS = ROOT / 'benchmarks' / 'programs' / 'typed-errors'
TWIN_OUTPUT = b'363117\n2500\n'
MODULES = {
    'parse.uni': '''
        export error Error {
            BadDigit = "bad digit",
            Empty,
        }
        export fn digit(c: u32) -> Error!u32 {
            if c == 0 { return fail(Error.Empty()) }
            if c < 48 or c > 57 { return fail(Error.BadDigit()) }
            return c - 48
        }
        export fn kind(c: u32) -> Error {
            if c == 0 { return Error.Empty() }
            return Error.BadDigit()
        }
    ''',
    'main.uni': '''
        import parse.{Error,digit,kind}
        fn pair(a: u32, b: u32) -> Error!u32 {
            let high = try digit(a)
            let low = try digit(b)
            if high == 9 { return fail(kind(low)) }
            return high * 10 + low
        }
        fn code(a: u32, b: u32) -> u32 {
            let stored = pair(a, b)
            if stored == digit(0) { return 1000 }
            if stored == digit(1) { return 2000 }
            return stored catch 3000
        }
        fn main() -> i32 {
            print(code(52, 50))
            print(code(0, 50))
            print(code(52, 7))
            print(code(57, 48))
            print(code(57, 49))
            return 0
        }
    ''',
}
MODULES_OUTPUT = b'42\n1000\n2000\n1000\n2000\n'
ENGINES = {'native': ('--target', 'native', '--release'),
           'clang-wasm': ('--target', 'wasm', '--release'),
           'direct-wasm': ('--target', 'wasm', '--wasm-backend', 'direct')}


def uni(*args):
    return subprocess.run([sys.executable, ROOT / 'uni.py', *args], capture_output=True, check=True, timeout=300)


def outputs(source, work):
    """Standard output of one program on the interpreter and each compiled backend."""
    found = {'interpreter': uni('run', source, '--steps', '50000000').stdout}
    for engine, flags in ENGINES.items():
        if engine != 'direct-wasm' and not shutil.which('clang'):
            continue
        out = Path(work) / engine
        uni('build', source, *flags, '-o', out)
        command = [out / 'program'] if engine == 'native' else ['node', ROOT / 'wasm-call.mjs', out]
        found[engine] = subprocess.run(command, capture_output=True, check=True, timeout=60).stdout
    return found


class TypedErrors(unittest.TestCase):
    def agree(self, source, expected):
        with tempfile.TemporaryDirectory() as work:
            for engine, stdout in outputs(source, work).items():
                with self.subTest(source=Path(source).name, engine=engine):
                    self.assertEqual(stdout, expected)

    def test_fixtures_agree_on_four_backends(self):
        for name, expected in FIXTURES.items():
            self.agree(ROOT / 'tests' / 'pass' / name, expected)
            self.assertIn(b'tests passed', uni('test', ROOT / 'tests' / 'pass' / name).stdout)

    def test_benchmark_twins_agree_on_four_backends(self):
        self.agree(TWINS / 'main.uni', TWIN_OUTPUT)
        self.agree(TWINS / 'string.uni', TWIN_OUTPUT)

    def test_exported_error_enum_crosses_modules_on_four_backends(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in MODULES.items():
                (Path(root) / name).write_text(textwrap.dedent(text))
            self.agree(Path(root) / 'main.uni', MODULES_OUTPUT)

    def test_session_reuse_matches_a_fresh_compile(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in MODULES.items():
                (Path(root) / name).write_text(textwrap.dedent(text))
            client = Path(root) / 'client.py'
            client.write_text(textwrap.dedent('''
                from pathlib import Path
                from semantic_session import SemanticSession
                from backend import CBackend
                from direct_wasm import DirectWasmBackend
                from ir import lower
                from modules import compile_path
                root = Path(__file__).parent
                path = root / 'main.uni'
                session = SemanticSession(max_entries=2)
                def bundle(ir):
                    return CBackend(ir).generate(), DirectWasmBackend(ir).generate()
                def fresh():
                    _, checker, diagnostics, _ = compile_path(path)
                    assert not diagnostics
                    return bundle(lower(checker))
                assert bundle(session.compile(path)) == fresh()
                assert bundle(session.compile(path)) == fresh()
                assert (session.hits, session.misses) == (1, 1)
                dependency = root / 'parse.uni'
                dependency.write_text(dependency.read_text().replace('Empty,', 'Empty,\\n    Later,'))
                assert bundle(session.compile(path)) == fresh()
                assert (session.hits, session.misses) == (1, 2)
            '''))
            done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'semantic_session.py', client],
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_typed_result_is_stored_as_a_code_and_a_value(self):
        layouts = BackendLayouts({})
        for target in ('wasm32', 'native64'):
            typed = layouts.layout(Ty('error', Ty('i32'), Ty('ParseError')), target)
            string = layouts.layout(Ty('error', Ty('i32')), target)
            with self.subTest(target=target):
                self.assertEqual([field.name for field in typed.fields], ['failed', 'value'])
                self.assertEqual((typed.size, string.size), (8, 32))


if __name__ == '__main__':
    unittest.main()

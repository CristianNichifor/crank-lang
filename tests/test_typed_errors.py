import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import benchmark_programs
from backend_layouts import BackendLayouts
from frontend import Ty

FIXTURES = {'typed-errors.crk': b'42\n-1\n-3\n0\n',
            'typed-errors-stored.crk': b'1\n2\n3\n0\n1000000000006\n7\n4\n99\n98\n2\n3\n'}
TWINS = ROOT / 'benchmarks' / 'programs' / 'typed-errors'
TWIN_CASES = {'9\n': 0, '20000\n': 0, '+5': 1}
TYPED_MAIN = '''
    error AppError {
        Missing = "zq-missing-config",
        Denied = "zq-access-denied",
        Plain,
    }
    fn pick(n: i32) -> AppError!i32 {
        if n == 1 { return fail(AppError.Missing()) }
        if n == 2 { return fail(AppError.Denied()) }
        if n == 3 { return fail(AppError.Plain()) }
        return n
    }
    fn main() -> AppError!RESULT {
        print(7)
        let a = try pick(0)
        let b = try pick(CASE)
        print(a + b)
        RETURN
    }
'''
# The same enum and failures, with a main that never reads a message.
UNREAD_MAIN = TYPED_MAIN.replace('AppError!RESULT', 'i32').replace('try pick', 'pick').replace(
    'pick(0)', 'pick(0) catch 40').replace('pick(CASE)', 'pick(2) catch 50').replace('RETURN', 'return 0')
MESSAGES = (b'zq-missing-config', b'zq-access-denied', b'AppError.Plain')
MODULES = {
    'parse.crk': '''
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
    'main.crk': '''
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


def crank(*args, check=True, data=None):
    return subprocess.run([sys.executable, ROOT / 'crank', *args], capture_output=True, check=check, timeout=300, input=data)


def outputs(source, work, data=b'', status=0):
    """Standard output of one program on the interpreter and each compiled backend."""
    ran = crank('run', source, '--steps', '50000000', check=False, data=data)
    assert ran.returncode == status, (ran.returncode, ran.stdout, ran.stderr)
    found = {'interpreter': ran.stdout}
    for engine, flags in ENGINES.items():
        if engine != 'direct-wasm' and not shutil.which('clang'):
            continue
        out = Path(work) / engine
        crank('build', source, *flags, '-o', out)
        command = [out / 'program'] if engine == 'native' else ['node', ROOT / 'wasm-call.mjs', out]
        ran = subprocess.run(command, capture_output=True, input=data, timeout=60)
        assert ran.returncode == status, (engine, ran.returncode, ran.stdout, ran.stderr)
        found[engine] = ran.stdout
    return found


class TypedErrors(unittest.TestCase):
    def agree(self, source, expected, data=b'', status=0):
        with tempfile.TemporaryDirectory() as work:
            for engine, stdout in outputs(source, work, data, status).items():
                with self.subTest(source=Path(source).name, engine=engine):
                    self.assertEqual(stdout, expected)

    def test_fixtures_agree_on_four_backends(self):
        for name, expected in FIXTURES.items():
            self.agree(ROOT / 'tests' / 'pass' / name, expected)
            self.assertIn(b'tests passed', crank('test', ROOT / 'tests' / 'pass' / name).stdout)

    def test_benchmark_twins_agree_on_four_backends(self):
        for data, status in TWIN_CASES.items():
            expected = b'error\n' if status else benchmark_programs.typed_errors_output(int(data))
            self.agree(TWINS / 'main.crk', expected, data.encode(), status)
            self.agree(TWINS / 'string.crk', expected, data.encode(), status)

    def test_twin_sizes_differ(self):
        cases = {case.name: case for case in benchmark_programs.GENERATORS['typed-errors']()}
        self.assertEqual(len({cases[size].stdout for size in benchmark_programs.SIZES}), 3)
        self.assertEqual(len({cases[size].data for size in benchmark_programs.SIZES}), 3)
        self.assertEqual(cases['medium'].stdout, b'363117\n2500\n')

    def test_typed_main_reports_the_static_message_on_four_backends(self):
        cases = {('i32', '0', 'return a + b'): (0, b'7\n0\n'), ('i32', '5', 'return a + b'): (5, b'7\n5\n'),
                 ('i32', '1', 'return a + b'): (1, b'7\nzq-missing-config\n'),
                 ('i32', '2', 'return a + b'): (1, b'7\nzq-access-denied\n'),
                 ('void', '0', 'return'): (0, b'7\n0\n'),
                 ('void', '3', 'return'): (1, b'7\nAppError.Plain\n')}
        with tempfile.TemporaryDirectory() as root:
            for (result, case, ending), (status, expected) in cases.items():
                source = Path(root) / f'main-{result}-{case}.crk'
                source.write_text(textwrap.dedent(TYPED_MAIN).replace('RESULT', result).replace('CASE', case).replace('RETURN', ending))
                self.agree(source, expected, status=status)

    def test_messages_are_emitted_only_for_a_typed_main(self):
        with tempfile.TemporaryDirectory() as root:
            typed, unread = Path(root) / 'typed.crk', Path(root) / 'unread.crk'
            typed.write_text(textwrap.dedent(TYPED_MAIN).replace('RESULT', 'i32').replace('CASE', '2').replace('RETURN', 'return a + b'))
            unread.write_text(textwrap.dedent(UNREAD_MAIN))
            self.agree(unread, b'7\n50\n')
            for engine, flags in ENGINES.items():
                if engine != 'direct-wasm' and not shutil.which('clang'):
                    continue
                for source, present in ((typed, True), (unread, False)):
                    out = Path(root) / f'{engine}-{source.stem}'
                    crank('build', source, *flags, '-o', out)
                    emitted = b''.join(path.read_bytes() for path in sorted(out.glob('module.*'))
                                       if path.suffix in {'.wasm', '.c'})
                    with self.subTest(engine=engine, source=source.name):
                        self.assertTrue(emitted)
                        for message in MESSAGES:
                            self.assertEqual(message in emitted, present, message)

    def test_root_export_of_a_typed_result_is_rejected_everywhere(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'main.crk'
            source.write_text('error A { X }\nexport fn f() -> A!i32 { return fail(A.X()) }\nfn main() -> i32 { return 0 }\n')
            commands = {'interpreter': ('run', source), 'check': ('check', source)}
            commands.update({engine: ('build', source, *flags, '-o', Path(root) / engine) for engine, flags in ENGINES.items()})
            for engine, command in commands.items():
                ran = crank(*command, check=False)
                with self.subTest(engine=engine):
                    self.assertNotEqual(ran.returncode, 0)
                    self.assertIn(b'error[E317]', ran.stdout + ran.stderr)

    def test_exported_error_enum_crosses_modules_on_four_backends(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in MODULES.items():
                (Path(root) / name).write_text(textwrap.dedent(text))
            self.agree(Path(root) / 'main.crk', MODULES_OUTPUT)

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
                path = root / 'main.crk'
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
                dependency = root / 'parse.crk'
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

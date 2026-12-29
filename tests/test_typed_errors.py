import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools.bench import benchmark_programs
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.frontend.frontend import Ty

FIXTURES = {'typed-errors.crk': b'42\n-1\n-3\n0\n',
            'task-errors.crk': b'19\nLoad.Cancelled task cancelled true\nLoad.Missing missing false\n-1\n3\n'
                               b'requested -10\n-20\nexpired Error.DeadlineExceeded\n-10\nmissing\n',
            'error-print-module-name.crk': b'Error.OutOfMemory Error.OutOfMemory\n'
                                           b'[Error.OutOfMemory] Box(Error) {value: Error.OutOfMemory}\n',
            'builtin-errors.crk': b'4\nError.OutOfMemory allocation failed\n3\nError.Overflow\n-1\n7\n'
                                  b'Error.OutOfMemory\n-2\nok memory PopError.BufferEmpty\n',
            'joined-error-exits.crk': b'-100 4\n927 16\n-1 23\n-2 23\n139\nfalse true\nfailed Error.Deep\n',
            'typed-errors-stored.crk': b'1\n2\n3\n0\n1000000000006\n7\n4\n99\n98\n2\n3\n',
            'catch-binding.crk': b'4 -1 -2 -3\nParseError.TooLong too long\n',
            'catch-binding-owned.crk': b'6 6 125\n3\n50\n53\ndenied\n50\n50\n',
            'catch-fall-through.crk': b'5\n2\n1\n1\ndisk full 3\n3\n4\n5\n2\n1\n1\nSaveError.Closed\n',
            'error-include.crk': b'0 5 AppError.Empty nothing to load\n1 1 AppError.OutOfMemory allocation failed\n'
                                 b'2 2 AppError.InvalidSize MemError.InvalidSize\n3 3 AppError.NotFound file not found\n'
                                 b'4\n4 4 AppError.Denied FileError.Denied\n5 4 AppError.Denied FileError.Denied\n'
                                 b'6 3 AppError.NotFound file not found\n7 2 AppError.InvalidSize MemError.InvalidSize\n'
                                 b'8 6 AppError.Corrupt LoadError.Corrupt\n9 33\n10 7 AppError.Usage bad usage\n'
                                 b'11 8 AppError.include include failed\n12 1 AppError.OutOfMemory allocation failed\n'
                                 b'13 2 AppError.InvalidSize MemError.InvalidSize\nLoadError.OutOfMemory 1\n',
            'shared-reason-errors.crk': b'Failure.NoRoom output buffer full\nFailure.NoRoom output buffer full\n'
                                        b'Failure.Full container full\nFailure.Empty container empty\n'
                                        b'Failure.IndexOutOfRange index out of range\nFailure.KeyNotFound key not found\n'
                                        b'Failure.NoRoom output buffer full\n',
            'error-include-same-message.crk': b'1 StreamError.Closed stream closed\n3 StreamError.Broken stream closed\n'
                                              b'4 StreamError.Gone stream closed\n8\n',
            'error-include-diamond.crk':
            b'0 0\n0 0\n1 2 AppError.OutOfMemory allocation failed\n'
            b'Outer.OutOfMemory allocation failed\n1 2 AppError.OutOfMemory allocation failed\n'
            b'Outer.OutOfMemory allocation failed\n2 3 AppError.Full Memory.Full\n'
            b'Outer.Full Memory.Full\n2 3 AppError.Full Memory.Full\nOuter.Full Memory.Full\n'
            b'3 6 AppError.BadDigit ParseError.BadDigit\nOuter.BadDigit ParseError.BadDigit\n'
            b'3 6 AppError.BadDigit ParseError.BadDigit\nOuter.BadDigit ParseError.BadDigit\n'
            b'4 7 AppError.TooLong line too long\nOuter.TooLong line too long\n'
            b'4 7 AppError.TooLong line too long\nOuter.TooLong line too long\n5 5\n'
            b'5 4 AppError.NoKey TableError.NoKey\nOuter.NoKey TableError.NoKey\n6 6\n'
            b'6 5 AppError.SameKey TableError.SameKey\nOuter.SameKey TableError.SameKey\n'
            b'7 8 AppError.Own AppError.Own\nOuter.Own AppError.Own\n'
            b'7 8 AppError.Own AppError.Own\nOuter.Own AppError.Own\n8 8\nOuter.Last\n8 8\n'
            b'Outer.Last\n',
            'error-memory.crk':
            b'0 AppError.OutOfMemory allocation failed\n1 AppError.OutOfMemory allocation failed\n'
            b'2 AppError.OutOfMemory allocation failed\n3 AppError.OutOfMemory allocation failed\n'
            b'4 AppError.OutOfMemory allocation failed\n5 AppError.NoKey TableError.NoKey\n'
            b'6 AppError.OutOfMemory allocation failed\n7 AppError.OutOfMemory allocation failed\n'
            b'8 AppError.OutOfMemory allocation failed\n9 5\n2 1\nLate.OutOfMemory\n16\n'
            b'AppError.OutOfMemory\n'}
BENCHMARK_CASES = {'9\n': 0, '20000\n': 0, '+5': 1}
TYPED_MAIN = '''
    error AppError {
        Missing = "zq-missing-config",
        Denied = "zq-access-denied",
        Plain,
    }
    fn pick(n: i32) -> AppError!i32 {
        if n == 1 { fail AppError.Missing }
        if n == 2 { fail AppError.Denied }
        if n == 3 { fail AppError.Plain }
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
        pub error Error {
            BadDigit = "bad digit",
            Empty,
        }
        error Spare { One }
        export fn digit(c: u32) -> Error!u32 {
            if c == 0 { fail Error.Empty }
            if c < 48 or c > 57 { fail Error.BadDigit }
            return c - 48
        }
        export fn kind(c: u32) -> Error {
            if c == 0 { return Error.Empty }
            return Error.BadDigit
        }
    ''',
    'main.crk': '''
        import parse.{Error,digit,kind}
        fn pair(a: u32, b: u32) -> Error!u32 {
            let high = try digit(a)
            let low = try digit(b)
            if high == 9 { fail kind(low) }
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
            print(pair(0, 50) catch |e| error_name(e).len as u32)
            let last = pair(57, 49) catch |e| {
                if e == Error.BadDigit { print(error_message(e)) }
                return 0
            }
            print(last)
            return 0
        }
    ''',
}
MODULES_OUTPUT = b'42\n1000\n2000\n1000\n2000\n11\nbad digit\n'
# One enum named Error per module: io includes mem and fs, and main reaches mem through io.
INCLUDING_MODULES = {
    'crank.toml': '[collections]\napp = "."\n',
    'mem.crk': '''
        pub error Error { OutOfMemory = "allocation failed", BadSize }
        export fn take(n: i32) -> Error!i32 {
            if n == 1 { fail Error.OutOfMemory }
            if n == 2 { fail Error.BadSize }
            return n
        }
    ''',
    'fs.crk': '''
        pub error Error { NotFound = "not found" }
        export fn open(n: i32) -> Error!i32 {
            if n == 3 { fail Error.NotFound }
            return n
        }
    ''',
    'io.crk': '''
        import "app:mem"
        import "app:fs"
        pub error Error {
            include fs.Error,
            include mem.Error,
            Closed,
        }
        export fn read(n: i32) -> Error!i32 {
            if n == 4 { fail Error.Closed }
            return try mem.take(n) + try fs.open(n)
        }
    ''',
    'main.crk': '''
        import "app:mem"
        import "app:io"
        error Error { First, include io.Error }
        fn run(n: i32) -> Error!i32 {
            if n == 5 { fail Error.First }
            let read = try io.read(n)
            // As a try does, but through the value of the error.
            let taken = mem.take(n - 5) catch |why| { fail why }
            return read + taken
        }
        fn main() {
            mut n = 1
            while n < 9 {
                let value = run(n) catch |e| {
                    match e {
                        Error.NotFound { print(1) }
                        Error.OutOfMemory { print(2) }
                        Error.BadSize { print(3) }
                        Error.Closed { print(4) }
                        Error.First { print(5) }
                    }
                    print(error_name(e), error_message(e), error_message(e).len)
                    n += 1
                    continue
                }
                print(value)
                n += 1
            }
        }
    ''',
}
INCLUDING_OUTPUT = (b'2\nError.OutOfMemory allocation failed 17\n3\nError.BadSize Error.BadSize 13\n1\nError.NotFound not found 9\n'
                    b'4\nError.Closed Error.Closed 12\n5\nError.First Error.First 11\n'
                    b'2\nError.OutOfMemory allocation failed 17\n3\nError.BadSize Error.BadSize 13\n19\n')
# The caller returns Outer; ERROR is that enum or one it includes.
PROPAGATION = '''
    ENUMS
    fn leaf(n: i32) -> ERROR!i32 {
        if n == 1 { fail ERROR.Y }
        return n
    }
    fn pass(n: i32) -> Outer!i32 {
        let a = try leaf(n)
        return a + 1
    }
    fn main() -> i32 { return pass(2) catch 9 }
'''
# Two enums, of which the program asks for the text of one variant set only.
NAMED_MAIN = '''
    error Used { Gone = "zq-used-message", Plain }
    error Unused { Never = "zq-unused-message" }
    fn pick(n: i32) -> Used!i32 {
        if n == 1 { fail Used.Gone }
        return n
    }
    fn other(n: i32) -> Unused!i32 {
        if n == 1 { fail Unused.Never }
        return n
    }
    fn main() {
        let a = other(1) catch |_| 5
        let b = pick(1) catch |e| { print(CALL(e), a) return }
        print(b)
    }
'''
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
        command = [out / host_target().program_name] if engine == 'native' else ['node', ROOT / 'runtime/js/wasm-call.mjs', out]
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

    def test_read_stdin_with_an_allocator_names_its_error(self):
        source = ROOT / 'tests/pass/error-read-stdin-allocator.crk'
        for size, expected in ((10, b'10 0 0\n'), (11, b'Failure.Odd Failure.Odd\n'),
                               (5000, b'Failure.InputTooLarge allocation failed\n')):
            self.agree(source, expected, b'x' * size)

    def test_a_read_that_does_not_fit_leaves_the_rest(self):
        # An arena of 64 bytes holds 48 bytes of input.
        for size, expected in ((48, b'48\n'), (49, b'Error.InputTooLarge 0 64\n'), (100, b'Error.InputTooLarge 51 64\n')):
            self.agree(ROOT / 'tests/pass/error-read-stdin-rest.crk', expected, b'x' * size)

    def test_the_benchmark_agrees_on_four_backends(self):
        for data, status in BENCHMARK_CASES.items():
            expected = b'error\n' if status else benchmark_programs.typed_errors_output(int(data))
            self.agree(ROOT / 'benchmarks/programs/typed-errors/main.crk', expected, data.encode(), status)

    def test_benchmark_sizes_differ(self):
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

    def test_error_text_is_emitted_only_for_the_enum_and_form_used(self):
        texts = (b'zq-used-message', b'Used.Gone', b'zq-unused-message', b'Unused.Never')
        for call, printed, present in (('error_message', b'zq-used-message 5\n', texts[:1]), ('error_name', b'Used.Gone 5\n', texts[1:2])):
            with tempfile.TemporaryDirectory() as root:
                source = Path(root) / 'main.crk'
                source.write_text(textwrap.dedent(NAMED_MAIN).replace('CALL', call))
                self.agree(source, printed)
                for engine, flags in ENGINES.items():
                    if engine != 'direct-wasm' and not shutil.which('clang'):
                        continue
                    out = Path(root) / engine
                    crank('build', source, *flags, '-o', out)
                    emitted = b''.join(path.read_bytes() for path in sorted(out.glob('module.*'))
                                       if path.suffix in {'.wasm', '.c'})
                    with self.subTest(engine=engine, call=call):
                        self.assertEqual([text for text in texts if text in emitted], list(present))

    def test_a_module_with_exports_outside_the_abi_can_be_checked_tested_and_run(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'main.crk'
            source.write_text(textwrap.dedent('''
                error A { X }
                type Point { x: i32 }
                pub(package) fn parse(line: []u8) -> A!usize {
                    if line.len == 0 { fail A.X }
                    return line.len
                }
                pub fn grow(point: mut Point) { point.x += 1 }
                pub fn read(point: ref Point) -> i32 { return point.x }
                pub fn double(n: i32) -> i32 { return n * 2 }
                test "parses" {
                    assert_equal(parse(view("abc")) catch 0, 3)
                    mut point = Point { x: double(2) }
                    grow(mut point)
                    assert_equal(read(point), 5)
                }
                fn main() { print(parse(view("")) catch 9) }
            '''))
            crank('check', source)
            tested = crank('test', '--backend', 'all', source)
            self.assertEqual(tested.stdout.count(b'1/1 tests passed'), 4, tested.stdout + tested.stderr)
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    self.assertEqual(crank('run', '--backend', backend, source).stdout.splitlines()[0], b'9')

    def test_exported_error_enum_crosses_modules_on_four_backends(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in MODULES.items():
                (Path(root) / name).write_text(textwrap.dedent(text))
            self.agree(Path(root) / 'main.crk', MODULES_OUTPUT)

    def test_included_enums_cross_modules_on_four_backends(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in INCLUDING_MODULES.items():
                (Path(root) / name).write_text(textwrap.dedent(text))
            self.agree(Path(root) / 'main.crk', INCLUDING_OUTPUT)

    def test_an_included_failure_adds_only_the_offset(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.ir.ir import lower
        from crank_lang.frontend.modules import compile_path

        def emitted(enums, error):
            with tempfile.TemporaryDirectory() as root:
                source = Path(root) / 'main.crk'
                source.write_text(textwrap.dedent(PROPAGATION).replace('ENUMS', enums).replace('ERROR', error))
                bundle = []
                for backend in (CBackend, DirectWasmBackend):
                    _, checker, diagnostics, _ = compile_path(source)
                    self.assertFalse(diagnostics)
                    bundle.append(backend(lower(checker)).generate()[0])
                return bundle
        same_c, same_wasm = emitted('error Outer { X, Y, Z }', 'Outer')
        first_c, first_wasm = emitted('error Inner { X, Y } error Outer { include Inner, Z }', 'Inner')
        later_c, later_wasm = emitted('error Other { Z } error Inner { X, Y } error Outer { include Other, include Inner }', 'Inner')
        # The first block has offset 0, so its codes travel unchanged.
        self.assertEqual(first_wasm, same_wasm)
        self.assertNotIn('.failed + ', same_c + first_c)
        # A later block costs i32.const 1, i32.add before leaving the inlined pass, and nothing else.
        offset_exit = b'\x41\x01\x6a\x0c'
        self.assertEqual((same_wasm.count(offset_exit), later_wasm.count(offset_exit)), (0, 1))
        self.assertEqual(len(later_wasm), len(same_wasm) + 3)
        self.assertEqual(later_c.count('.failed + 1u'), 1)
        # Beside the sum, Clang is told that it is a failure; that line emits no code.
        known = '        UNI_ASSUME(u_v_3.failed != 0);\n'
        self.assertEqual(later_c.count(known), 1)
        self.assertEqual(later_c.replace('.failed + 1u', '.failed').replace(known, ''), first_c)

    def test_a_string_error_names_the_fix(self):
        for name in ('error-without-enum', 'typed-error-fail-string'):
            ran = crank('check', ROOT / 'tests' / 'reject' / f'{name}.crk', check=False)
            with self.subTest(name=name):
                self.assertIn(b'error[E316]', ran.stdout + ran.stderr)
                self.assertIn(b'help: Declare the errors with error Error { ... }', ran.stdout + ran.stderr)
                self.assertIn(b'mem.Error', ran.stdout + ran.stderr)

    def test_the_hint_of_a_mismatched_try_names_include_and_catch(self):
        for name in ('typed-error-try-mismatch', 'error-include-one-way', 'builtin-error-not-included'):
            ran = crank('check', ROOT / 'tests' / 'reject' / f'{name}.crk', check=False)
            with self.subTest(name=name):
                self.assertIn(b'error[E311]', ran.stdout + ran.stderr)
                self.assertRegex(ran.stdout + ran.stderr, rb'help: .*[Ii]nclude.*catch \|e\|')

    def test_the_hint_of_an_allocating_builtin_names_the_memory_error(self):
        # An enum that declares the same variants cannot include mem.Error.
        for name, way in (('error-memory-not-included', rb'import "base:mem" and add include mem\.Error to error'),
                          ('error-memory-own-enum', rb'include cannot join mem\.Error and \w+, which both declare')):
            ran = crank('check', ROOT / 'tests' / 'reject' / f'{name}.crk', check=False)
            with self.subTest(name=name):
                self.assertRegex(ran.stdout + ran.stderr, rb'help: .*OutOfMemory: ' + way)

    def test_session_reuse_follows_an_included_enum(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in INCLUDING_MODULES.items():
                (Path(root) / name).write_text(textwrap.dedent(text))
            client = Path(root) / 'client.py'
            client.write_text(textwrap.dedent('''
                from pathlib import Path
                from crank_lang.incremental.semantic_session import SemanticSession
                from crank_lang.backends.c.backend import CBackend
                from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
                from crank_lang.ir.ir import lower
                from crank_lang.frontend.modules import compile_path
                root = Path(__file__).parent
                path = root / 'main.crk'
                session = SemanticSession(max_entries=2)
                def bundle(ir):
                    return CBackend(ir).generate(), DirectWasmBackend(ir).generate()
                def fresh():
                    _, checker, diagnostics, _ = compile_path(path)
                    assert not diagnostics
                    return bundle(lower(checker))
                first = fresh()
                assert bundle(session.compile(path)) == first
                # A variant more in fs moves the blocks after it in io and main.
                dependency = root / 'fs.crk'
                dependency.write_text(dependency.read_text().replace('{ NotFound', '{ Busy, NotFound', 1))
                main = path.read_text()
                path.write_text(main.replace('Error.First { print(5) }', 'Error.First { print(5) } Error.Busy { print(6) }'))
                moved = fresh()
                assert moved != first
                assert bundle(session.compile(path)) == moved
                path.write_text(path.read_text().replace('print(5)', 'print(7)'))
                assert bundle(session.compile(path)) == fresh()
            '''))
            done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'crank_lang/incremental/compiler_bootstrap.py', client],
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_session_reuse_matches_a_fresh_compile(self):
        with tempfile.TemporaryDirectory() as root:
            for name, text in MODULES.items():
                (Path(root) / name).write_text(textwrap.dedent(text))
            client = Path(root) / 'client.py'
            client.write_text(textwrap.dedent('''
                from pathlib import Path
                from crank_lang.incremental.semantic_session import SemanticSession
                from crank_lang.backends.c.backend import CBackend
                from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
                from crank_lang.ir.ir import lower
                from crank_lang.frontend.modules import compile_path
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
                # A body edit elsewhere reuses the functions that handle and name errors.
                path.write_text(path.read_text().replace('return 1000', 'return 1001'))
                assert bundle(session.compile(path)) == fresh()
                path.write_text(path.read_text().replace('== Error.BadDigit', '== Error.Empty'))
                assert bundle(session.compile(path)) == fresh()
            '''))
            done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'crank_lang/incremental/compiler_bootstrap.py', client],
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_error_exits_of_a_last_if_are_joined(self):
        # Without the one exit, the path around the `if` saves registers as well.
        with tempfile.TemporaryDirectory() as out:
            subprocess.run([sys.executable, ROOT / 'crank', 'build', ROOT / 'tests/pass/joined-error-exits.crk', '--target',
                            'native', '-o', out], cwd=ROOT, check=True, capture_output=True, timeout=120)
            c = (Path(out) / 'module.c').read_text()
        for name, join in (('step', 'UNI_CJOIN'), ('each', 'UNI_EJOIN'), ('sign', 'UNI_CJOIN')):
            with self.subTest(name=name):
                body = re.search(rf'^static [^;\n]*u_function_{name}_\w+\([^;]*?\)\n(?:#line[^\n]*\n)?\{{.*?^\}}', c, re.M | re.S).group()
                arm = body[body.index('joined_result;'):]
                self.assertEqual(arm.count(join + '(joined_result); return joined_result;'), 1)
                self.assertNotIn('return ', arm[:arm.index(join)])
                self.assertIn('UNI_LEAVE(', arm)

    def test_a_result_is_stored_as_a_code_and_a_value(self):
        layouts = BackendLayouts({})
        for target in ('wasm32', 'native64'):
            typed = layouts.layout(Ty('error', Ty('i32'), Ty('ParseError')), target)
            with self.subTest(target=target):
                self.assertEqual([field.name for field in typed.fields], ['failed', 'value'])
                self.assertEqual(typed.size, 8)


if __name__ == '__main__':
    unittest.main()

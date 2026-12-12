"""Independent compiler-style workload oracle and four execution engines."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build, native_call
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'examples/compiler-workload/main.crk'
FIXTURES = [
    b'let x = 2 + 3 * 4; let y = x * 2 + 1;', b'',
    b'let x = 1; let x = 2;', b'let x = missing + 1;', b'let x = 1 + ;',
    b'let x = 2147483648;', b'let x = 2147483647 + 1;',
    b'let x = 65536 * 65536;', 'let café = 1;'.encode(), b'\xc3(',
    b'let x = 0 * 2147483647; let y = x + 2147483647;',
    b'let x = x;', b'let x = 1', b'let x = 1; let y = 2 @;',
    b'let x = 1; let y = x + ;', b'let x = 1; let y = x + missing;',
    b'let x = 2147483647 * 0;',
    b'let x = 65536 * 65536 * 0;',
    b'let x = next; let next = 1;',
    b'\tlet let2_a=1+2*3;\r\nlet z = let2_a+4*5+6;\n',
    b'let = 1;',
    b'let x 1;',
    b'let x = (1);',
    b'let x = 1;;',
    b'let x = 1 + 2147483647 + 0;',
    b'let let = 1;',
    b'let x = 2 ** 3;',
    b'let _x = 1;', b'let x = 1_2;',
]


def oracle(source):
    """Use whole-statement regex validation and term splitting, no language IR."""
    try:
        text = source.decode('utf-8')
    except UnicodeDecodeError:
        return 1
    if len(source) > 65536:
        return 1
    # Independently validate lexical coverage; a character whitelist cannot
    # distinguish internal identifier underscores from unsupported token starts.
    lexemes = re.finditer(r'[a-z][a-z0-9_]*|(?P<integer>[0-9]+)|[=+*; \t\r\n]+', text)
    lexical_end = 0
    for lexeme in lexemes:
        if lexeme.start() != lexical_end:
            return 1
        lexical_end = lexeme.end()
        number = lexeme['integer']
        if number is not None:
            # Avoid Python's decimal conversion limit for leading-zero input.
            number = number.lstrip('0') or '0'
            if len(number) > 10 or (len(number) == 10 and number > '2147483647'):
                return 1
    if lexical_end != len(text):
        return 1
    atom = r'(?:[0-9]+|(?!(?:let)\b)[a-z][a-z0-9_]*)'
    expr = atom + r'(?:\s*[*+]\s*' + atom + r')*'
    statement = re.compile(r'\s*let\s+((?!(?:let)\b)[a-z][a-z0-9_]*)\s*=\s*(' + expr + r')\s*;')
    statements, pos = [], 0
    while text[pos:].strip():
        match = statement.match(text, pos)
        if not match:
            return 2
        statements.append(match.groups())
        pos = match.end()
    symbols, digest = {}, 17
    try:
        for name, expression in statements:
            if name in symbols:
                return 3
            total = 0
            for term in expression.split('+'):
                product = 1
                for item in term.split('*'):
                    item = item.strip()
                    product *= int(item.lstrip('0') or '0') if item.isdecimal() else symbols[item]
                    if product > 2147483647:
                        return 3
                total += product
                if total > 2147483647:
                    return 3
            symbols[name] = total
            for value in (total, *name.encode()):
                digest = (digest * 131 + value) % 2147483647
    except KeyError:
        return 3
    return digest + 4


def generated(count):
    return ''.join(f'let v{i:04d} = ' + ('1' if i == 0 else f'v{i-1:04d} + 1 * 2') + ';\n'
                   for i in range(count)).encode()


def stress_source(which):
    if which in (0, 1):
        return b' ' * (65536 + which)
    if which == 2:
        return b'let x = ' + b'0' * 8192 + b'1;'
    return b'let x = 1' + b' + 1 * 2' * 511 + b';'


class CompilerWorkloadTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = checked(SOURCE)

    def cases(self, large=False):
        counts = (0, 1, 16, 128, 512, 513) if large else (0, 1, 4)
        calls = [('fixture', [i]) for i in range(len(FIXTURES))]
        expected = [oracle(source) for source in FIXTURES]
        calls.extend(('verify', [n]) for n in counts)
        expected.extend(oracle(generated(n)) if n <= 512 else 1 for n in counts)
        if large:
            calls.extend(('stress', [n]) for n in range(4))
            expected.extend(oracle(stress_source(n)) for n in range(4))
        return calls, expected

    def test_oracle_diagnostic_categories(self):
        self.assertEqual([oracle(s) for s in FIXTURES][2:10], [3, 3, 2, 1, 3, 3, 1, 1])

    def test_oracle_boundaries_and_long_literal(self):
        self.assertEqual([oracle(stress_source(n)) for n in range(4)],
                         [21, 1, oracle(b'let x = 1;'), oracle(b'let x = 1023;')])
        self.assertEqual([oracle(s) for s in FIXTURES[16:]],
                         [oracle(b'let x = 0;'), 3, 3,
                          oracle(b'let let2_a = 7; let z = 33;'), 2, 2, 1, 2, 3, 2, 2, 1, 1])

    def test_interpreter_smoke_and_cleanup(self):
        calls, expected = self.cases()
        vm = Interpreter(self.ir, limit=2000000)
        for (name, args), value in zip(calls, expected):
            with self.subTest(name=name, args=args):
                vm.steps = 0
                argument = 'which' if name == 'fixture' else 'count'
                result = vm.invoke(self.ir.functions[name], {argument: Cell(args[0])})
                self.assertEqual(result, value)
                self.assertEqual(vm.live, 0)

    def test_compiled_engines_and_larger_generated_inputs(self):
        calls, expected = self.cases(large=True)
        with tempfile.TemporaryDirectory() as directory:
            build(self.ir, directory, target='native', optimize=True)
            for (name, args), value in zip(calls, expected):
                self.assertEqual(native_call(directory, name, args), value, (name, args))
        for engine in ('direct', 'clang'):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as directory:
                if engine == 'direct':
                    build_direct(self.ir, directory, wasm_memory_pages=64)
                else:
                    build(self.ir, directory, target='wasm', optimize=True, wasm_memory_pages=64)
                self.assertEqual(self.execute(Path(directory), calls),
                                 [{'value': str(value)} for value in expected])

    def test_native_sanitizers_and_leaks(self):
        status = Path('/proc/self/status')
        if status.exists():
            traced = re.search(r'^TracerPid:\s*(\d+)', status.read_text(), re.MULTILINE)
            if traced and int(traced[1]):
                self.skipTest('LSan requires an untraced process; leak detection was not run')
        if not shutil.which('clang'):
            self.skipTest('Clang is not installed')
        source, manifest = CBackend(self.ir).generate()
        calls, expected = self.cases()
        calls.extend([('verify', [128]), ('verify', [512])])
        expected.extend(oracle(generated(n)) for n in (128, 512))
        calls.extend(('stress', [n]) for n in range(4))
        expected.extend(oracle(stress_source(n)) for n in range(4))
        body = '\n'.join(f'if ({manifest[name]["symbol"]}({args[0]}) != {value}ULL) return {i+1};'
                         for i, ((name, args), value) in enumerate(zip(calls, expected)))
        driver = '\n#undef main\nint main(void) {\n' + body + '\nreturn 0; }\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'probe.c').write_text('#define main unused_workload_main\n' + source + driver)
            subprocess.run([shutil.which('clang'), '-std=c11', '-O1', '-g',
                            '-fsanitize=address,undefined', '-fno-omit-frame-pointer',
                            path / 'probe.c', '-lm', '-o', path / 'probe'],
                           check=True, capture_output=True, timeout=60)
            result = subprocess.run([path / 'probe'], capture_output=True, timeout=30,
                                    env={**os.environ, 'ASAN_OPTIONS': 'detect_leaks=1:halt_on_error=1',
                                         'UBSAN_OPTIONS': 'halt_on_error=1'})
            if (result.returncode != 0
                    and b'LeakSanitizer has encountered a fatal error.' in result.stderr
                    and b'LeakSanitizer does not work under ptrace' in result.stderr):
                self.skipTest('LSan runtime detected ptrace; leak detection was not run')
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(result.stderr, b'')
            self.assertEqual(result.stdout, b'')


if __name__ == '__main__':
    unittest.main()

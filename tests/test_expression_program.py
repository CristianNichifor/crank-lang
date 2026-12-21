"""One protocol oracle for the Unified expression evaluator and its native ports."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / 'examples/expression-evaluator.crk'
PORTS = ROOT / 'benchmarks/programs/expressions'


def vectors():
    for label, data, output in (
        ('empty', b'', b'0 0\n'),
        ('only whitespace', b'\r\n \t\r\n\t', b'0 0\n'),
        ('sample', (PORTS / 'sample.txt').read_bytes(), b'4 20\n'),
        ('left associative', b'20-7-2\n3*4*2+9-7\n', b'2 37\n'),
        ('precedence and whitespace', b'\t001 - - ( 2 * -3 )\r\n--4 * 3', b'2 7\n'),
        ('signed minimum', b'(-2147483647-1)\n2147483647', b'2 -1\n'),
        ('maximum combined depth', b'-(' * 16 + b'1' + b')' * 16, b'1 1\n'),
        ('maximum parentheses', b'(' * 32 + b'1' + b')' * 32, b'1 1\n'),
    ):
        yield label, data, 0, output
    for label, data in (
        ('trailing operator', b'1+'), ('truncated group', b'3*(4+5'),
        ('stray close', b'1)'), ('empty group', b'()'), ('unary plus', b'+1'),
        ('multiple literals', b'12 34'), ('unsupported operator', b'3/2'),
        ('newline in group', b'(1\n+2)'), ('early valid line', b'42\n1*\n'),
        ('binary NUL', b'1\0'), ('binary Ctrl-Z', b'1\x1a'),
        ('non-ASCII', b'\xff'), ('missing unary operand', b'-'),
        ('excess parentheses', b'(' * 33 + b'1' + b')' * 33),
        ('excess unary depth', b'-' * 33 + b'1'),
        ('combined nesting overflow', b'-(' * 16 + b'-1' + b')' * 16),
        ('literal overflow', b'2147483648'), ('negative literal overflow', b'-2147483648'),
        ('add overflow', b'2147483647+1-1'), ('subtract overflow', b'-2147483647-2'),
        ('product overflow', b'46341*46341*0'), ('unary overflow', b'--(-2147483647-1)'),
        ('running sum overflow', b'2147483647\n1\n-1'),
        ('input too large', b'1' + b' ' * 1048576),
    ):
        yield label, data, 1, b'error\n'


class ExpressionProgramTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.ir = checked(PROGRAM)

    def verify_protocol(self, command):
        for label, data, status, stdout in vectors():
            with self.subTest(case=label):
                result = subprocess.run(command, input=data, capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout), (status, stdout),
                                 result.stderr.decode(errors='replace'))

    def test_interpreter(self):
        self.verify_protocol([sys.executable, ROOT / 'crank', 'run', PROGRAM])

    @unittest.skipUnless(shutil.which('clang'), 'Clang required for native Unified')
    def test_native(self):
        dest = self.folder / 'native'
        build(self.ir, dest, target='native', optimize=True, native_artifact='exe')
        # A scalar mut parameter is exclusive for the call (SPEC.md static rules).
        self.assertIn('uni_usize *restrict arg_pos', (dest / 'module.c').read_text())
        self.verify_protocol([dest / host_target().program_name])

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'Clang and Node required')
    def test_clang_wasm(self):
        dest = self.folder / 'clang-wasm'
        build(self.ir, dest, target='wasm', optimize=True)
        self.verify_protocol(['node', ROOT / 'runtime/js/wasm-call.mjs', dest, '__run'])

    @unittest.skipUnless(shutil.which('node'), 'Node required for direct Wasm')
    def test_direct_wasm(self):
        dest = self.folder / 'direct-wasm'
        build_direct(self.ir, dest)
        self.verify_protocol(['node', ROOT / 'runtime/js/wasm-call.mjs', dest, '__run'])

    def check_port(self, name, args):
        tool = shutil.which(name)
        if not tool:
            self.skipTest(f'{name} is unavailable')
        subprocess.run([tool, *args], check=True, timeout=120)
        self.verify_protocol([self.port_path(name)])

    def port_path(self, name):
        return self.folder / (name + ('.exe' if sys.platform == 'win32' else ''))

    def test_c(self):
        self.check_port('clang', ['-std=c11', '-O3', '-Wall', '-Wextra', '-Werror',
                                  *host_target().link_options(), PORTS / 'main.c', '-o', self.port_path('clang')])

    def test_rust(self):
        self.check_port('rustc', ['--edition=2021', '-C', 'opt-level=3', '-C', 'overflow-checks=yes',
                                  PORTS / 'main.rs', '-o', self.port_path('rustc')])

    def test_go(self):
        self.check_port('go', ['build', '-trimpath', '-o', self.port_path('go'), PORTS / 'main.go'])

    def test_zig(self):
        self.check_port('zig', ['build-exe', PORTS / 'main.zig', '-O', 'ReleaseSafe', '-lc',
                                '--cache-dir', self.folder / 'zig-cache', f'-femit-bin={self.port_path("zig")}'])

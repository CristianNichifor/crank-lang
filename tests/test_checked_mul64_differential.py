"""Checked 64-bit multiplication of runtime operands on every backend.

Optimized Clang turns the checked u64/i64 product test into a 128-bit
multiply, which wasm32 lowers to compiler-rt's __multi3; the Clang Wasm link
must still succeed and agree with the interpreter, native code and Direct
Wasm on overflow and non-overflow products.

Run: python3 -m unittest tests.test_checked_mul64_differential -v
"""
from contextlib import redirect_stderr
import faulthandler
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import traceback
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_wasm_checked_numeric_differential import (  # noqa: E402
    CLANG, NODE, ROOT, RUNNER, compile_source, interpret, js_number, lower)

SOURCE = '''
export extern "C" fn mul_u64(a: u64, b: u64) -> u64 { return a * b }
export extern "C" fn mul_i64(a: i64, b: i64) -> i64 { return a * b }
export extern "C" fn power_u64(base: u64, n: i32) -> u64 { mut r: u64 = 1 mut i = 0 while i < n { r = r * base i += 1 } return r }
'''

U64_MAX, I64_MIN, I64_MAX = 2**64 - 1, -2**63, 2**63 - 1
CASES = [
    ('mul_u64', (0, U64_MAX)), ('mul_u64', (1, U64_MAX)), ('mul_u64', (U64_MAX, 1)),
    ('mul_u64', (2**32, 2**32 - 1)), ('mul_u64', (2**32 - 1, 2**32 + 1)),
    ('mul_u64', (3, U64_MAX // 3)), ('mul_u64', (3, U64_MAX // 3 + 1)),
    ('mul_u64', (2**32, 2**32)), ('mul_u64', (U64_MAX, 2)), ('mul_u64', (U64_MAX, U64_MAX)),
    ('mul_i64', (I64_MIN, 1)), ('mul_i64', (-1, I64_MAX)), ('mul_i64', (I64_MIN, 0)),
    ('mul_i64', (-1, I64_MIN)), ('mul_i64', (I64_MIN, -1)),
    ('mul_i64', (3037000499, 3037000499)), ('mul_i64', (3037000500, 3037000500)),
    ('mul_i64', (-3037000500, 3037000500)), ('mul_i64', (2**32, -2**31)),
    ('mul_i64', (2**32, 2**31)), ('mul_i64', (2, -2**62)), ('mul_i64', (-2, -2**62)),
    ('mul_i64', (-7, 1234567890123)),
    ('power_u64', (3, 40)), ('power_u64', (3, 41)), ('power_u64', (2, 63)), ('power_u64', (2, 64)),
]


def _export_outcome(code, output, errors):
    from crank_lang.tooling.run_tests import TRAP_REPORT
    if code == 0:
        return {'value': output.strip()}
    # A loader failure, access violation or bare signal must never count
    # as a successful overflow or bounds trap.
    signals = (86, 0xC000001D, 0x80000003) if sys.platform == 'win32' else (-signal.SIGILL, -signal.SIGTRAP)
    if code in signals and TRAP_REPORT.fullmatch(errors.rstrip('\r\n').split('\n')[-1]):
        return {'trap': True}
    return {'exit': code}


def subprocess_outcomes(directory, cases, expected):
    """Read each integer export in a fresh child and verify any trap report."""
    from crank_lang.backends.c.backend import PYCTYPES
    manifest = json.loads((directory / 'module.json').read_text())
    outcomes = []
    for (name, args), want in zip(cases, expected, strict=True):
        spec = manifest[name]
        signature = [PYCTYPES[t].__name__ for t in (spec['return'], *spec['params'])]
        run = subprocess.run([sys.executable, '-I', '-S', ROOT / 'tests/support/native-integer-export.py',
                              directory / 'module.so', spec['symbol'], json.dumps(signature), *map(str, args)],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)
        outcome = _export_outcome(run.returncode, run.stdout, run.stderr)
        if outcome != want:
            sys.stderr.write(run.stderr)
        outcomes.append(outcome)
    return outcomes


def native_outcomes(directory, cases, expected):
    """Call each export in an isolated child, so a trap ends only that child."""
    if sys.platform == 'win32':
        return subprocess_outcomes(directory, cases, expected)
    from crank_lang.backends.c.backend import native_call
    from tools.checks.conformance import no_core_dump
    outcomes = []
    for (name, args), want in zip(cases, expected, strict=True):
        with tempfile.TemporaryFile(mode='w+') as faults:
            read, write = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(read)
                try:
                    no_core_dump()
                    # faulthandler re-raises through the previous disposition.
                    # An inherited runtime handler can swallow that signal.
                    # Reset only the child before capturing fault diagnostics.
                    faulthandler.disable()
                    for sig in (signal.SIGILL, signal.SIGTRAP, signal.SIGSEGV):
                        signal.signal(sig, signal.SIG_DFL)
                    faulthandler.enable(file=faults)
                    value = native_call(directory, name, [str(a) for a in args])
                    os.write(write, str(value).encode())
                except BaseException:
                    traceback.print_exc(file=faults)
                    faults.flush()
                    os._exit(1)
                os._exit(0)
            os.close(write)
            with os.fdopen(read) as pipe:
                text = pipe.read()
            _, status = os.waitpid(pid, 0)
            code = os.waitstatus_to_exitcode(status)
            if code in (-signal.SIGILL, -signal.SIGTRAP):
                outcome = {'trap': True}
            elif code == 0:
                outcome = {'value': text}
            else:
                outcome = {'exit': code}
            if outcome != want:
                faults.seek(0)
                sys.stderr.write(faults.read())
            outcomes.append(outcome)
    return outcomes


class SubprocessOutcomeTests(unittest.TestCase):
    def test_windows_faults_require_a_trap_report(self):
        report = "source.crk:1:7: error[R004]: Index out of bounds\r\n"
        with patch.object(sys, 'platform', 'win32'):
            for code in (86, 0xC000001D, 0x80000003):
                self.assertEqual(_export_outcome(code, '', report), {'trap': True})
                self.assertEqual(_export_outcome(code, '', ''), {'exit': code})
            for code in (1, 0xC0000005):
                self.assertEqual(_export_outcome(code, '', report), {'exit': code})


@unittest.skipUnless(hasattr(os, 'fork'), 'Native outcomes require os.fork')
class NativeOutcomeTests(unittest.TestCase):
    def test_child_signals(self):
        cases = [
            (signal.SIGILL, {'trap': True}, {'trap': True}, False),
            (signal.SIGTRAP, {'trap': True}, {'trap': True}, False),
            (signal.SIGILL, {'value': '7'}, {'trap': True}, True),
            (signal.SIGSEGV, {'trap': True}, {'exit': -signal.SIGSEGV}, True),
        ]
        for sig, want, expected, diagnostic in cases:
            with self.subTest(signal=sig, want=want):
                stderr = io.StringIO()
                with patch('crank_lang.backends.c.backend.native_call',
                           side_effect=lambda *args: os.kill(os.getpid(), sig)), redirect_stderr(stderr):
                    got = native_outcomes(None, [('test', ())], [want])
                self.assertEqual(got, [expected])
                if diagnostic:
                    self.assertIn('Fatal Python error', stderr.getvalue())
                else:
                    self.assertEqual(stderr.getvalue(), '')

    def test_inherited_signal_dispositions(self):
        from tools.checks.conformance import no_core_dump

        def prepare_child():
            no_core_dump()
            faulthandler.disable()
            for sig in (signal.SIGILL, signal.SIGTRAP, signal.SIGSEGV):
                signal.signal(sig, signal.SIG_IGN)

        with patch('tools.checks.conformance.no_core_dump', side_effect=prepare_child):
            self.test_child_signals()

    def test_child_python_exception(self):
        stderr = io.StringIO()
        with patch('crank_lang.backends.c.backend.native_call',
                   side_effect=ValueError('injected exception')), redirect_stderr(stderr):
            got = native_outcomes(None, [('test', ())], [{'trap': True}])
        self.assertEqual(got, [{'exit': 1}])
        self.assertIn('ValueError: injected exception', stderr.getvalue())

    def test_successful_child(self):
        stderr = io.StringIO()
        with patch('crank_lang.backends.c.backend.native_call',
                   return_value=7), redirect_stderr(stderr):
            got = native_outcomes(None, [('test', ())], [{'value': '7'}])
        self.assertEqual(got, [{'value': '7'}])
        self.assertEqual(stderr.getvalue(), '')


@unittest.skipUnless(NODE and CLANG, 'Node and Clang are required for Wasm differential execution')
class CheckedMul64DifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from crank_lang.backends.c.backend import build as clang_build
        from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
        _, _, checker, diagnostics = compile_source(SOURCE)
        if diagnostics:
            raise AssertionError('\n'.join(d.message for d in diagnostics))
        cls.cases = [(name, name, None, args) for name, args in CASES]
        cls.interpreter = interpret(lower(checker), cls.cases)
        calls = json.dumps([(name, [js_number(a) for a in args]) for name, args in CASES])
        with tempfile.TemporaryDirectory() as temp:
            direct, clang = Path(temp, 'direct'), Path(temp, 'clang')
            direct_build(checker, direct)
            clang_build(checker, clang, target='both', optimize=True, native_artifact='shared')
            cls.native = native_outcomes(clang, CASES, cls.interpreter)
            if sys.platform != 'win32':
                # Exercise the fork-free path against the same compiled exports.
                cls.subprocess_native = subprocess_outcomes(clang, CASES, cls.interpreter)
            runs = [subprocess.run(
                [NODE, '--input-type=module', '-e', RUNNER,
                 (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), str(directory)],
                input=calls, capture_output=True, text=True, timeout=120, check=True)
                for directory in (direct, clang)]
        cls.direct, cls.clang = (json.loads(run.stdout) for run in runs)

    def test_backends_agree(self):
        expected = self.interpreter
        if sys.platform != 'win32':
            self.assertEqual(self.subprocess_native, expected)
        self.assertEqual({'trap', 'value'}, {next(iter(o)) for o in expected})
        for label, actual in (('native', self.native), ('clang-wasm', self.clang),
                              ('direct-wasm', self.direct)):
            mismatches = [(case, want, got) for case, want, got
                          in zip(CASES, expected, actual, strict=True) if want != got]
            self.assertEqual(mismatches, [], label)


if __name__ == '__main__':
    unittest.main()

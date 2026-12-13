"""Checked 64-bit multiplication of runtime operands on every backend.

Optimized Clang turns the checked u64/i64 product test into a 128-bit
multiply, which wasm32 lowers to compiler-rt's __multi3; the Clang Wasm link
must still succeed and agree with the interpreter, native code and Direct
Wasm on overflow and non-overflow products.

Run: python3 -m unittest tests.test_checked_mul64_differential -v
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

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


def native_outcomes(directory, cases):
    """Call each export in a forked child, so a trap ends only that child."""
    from crank_lang.backends.c.backend import native_call
    outcomes = []
    for name, args in cases:
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read)
            try:
                value = native_call(directory, name, [str(a) for a in args])
                os.write(write, str(value).encode())
            finally:
                os._exit(0)
        os.close(write)
        with os.fdopen(read) as pipe:
            text = pipe.read()
        _, status = os.waitpid(pid, 0)
        outcomes.append({'trap': True} if os.WIFSIGNALED(status) else {'value': text})
    return outcomes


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
        calls = json.dumps([(name, [js_number(a) for a in args]) for name, args in CASES])
        with tempfile.TemporaryDirectory() as temp:
            direct, clang = Path(temp, 'direct'), Path(temp, 'clang')
            direct_build(checker, direct)
            clang_build(checker, clang, target='both', optimize=True, native_artifact='shared')
            cls.native = native_outcomes(clang, CASES)
            runs = [subprocess.run(
                [NODE, '--input-type=module', '-e', RUNNER,
                 (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), str(directory)],
                input=calls, capture_output=True, text=True, timeout=120, check=True)
                for directory in (direct, clang)]
        cls.direct, cls.clang = (json.loads(run.stdout) for run in runs)
        cls.interpreter = interpret(lower(checker), cls.cases)

    def test_backends_agree(self):
        expected = self.interpreter
        self.assertEqual({'trap', 'value'}, {next(iter(o)) for o in expected})
        for label, actual in (('native', self.native), ('clang-wasm', self.clang),
                              ('direct-wasm', self.direct)):
            mismatches = [(case, want, got) for case, want, got
                          in zip(CASES, expected, actual, strict=True) if want != got]
            self.assertEqual(mismatches, [], label)


if __name__ == '__main__':
    unittest.main()

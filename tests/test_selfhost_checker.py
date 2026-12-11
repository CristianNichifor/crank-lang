"""Differential tests for the self-hosted scalar-subset checker.

Each case runs selfhost/checker-driver.uni and 'uni.py check' on the same
source and compares (code, line, column) of every diagnostic, in order. A
driver E900 means the source is outside the subset; the case is then skipped
for the corpus scan and is a failure for the hand-written cases.
"""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'selfhost' / 'checker-driver.uni'
PYTHON_DIAGNOSTIC = re.compile(r':(\d+):(\d+): error\[(E\d+)\]')

CASES = {
    'valid': 'fn add(a: i32, b: i32) -> i32 {\n    let c = a + b * 2\n    return c\n}\n'
             'fn main() -> i32 {\n    let x: u8 = 200\n    return add(1, 2)\n}\n',
    'literal_range': 'fn f() -> u8 {\n    let y: u8 = 256\n    return y\n}\n',
    'negative_unsigned': 'fn f() -> u32 {\n    return -1\n}\n',
    'negative_signed_limit': 'fn f() -> i32 {\n    return -2147483648\n}\n',
    'unknown_name': 'fn f() -> i32 {\n    return q\n}\n',
    'unknown_function': 'fn f() -> i32 {\n    return g(1)\n}\n',
    'arity': 'fn g(a: i32) -> i32 { return a }\nfn f() -> i32 {\n    return g(1, 2)\n}\n',
    'argument_type': 'fn g(a: bool) -> i32 { return 1 }\nfn f() -> i32 {\n    return g(1)\n}\n',
    'duplicate_declaration': 'fn f() -> i32 { return 1 }\nfn f() -> i32 { return 2 }\n',
    'reserved_declaration': 'fn print() -> i32 { return 1 }\n',
    'duplicate_parameter': 'fn f(a: i32, a: i32) -> i32 { return a }\n',
    'duplicate_local': 'fn f() -> i32 {\n    let a = 1\n    let a = 2\n    return a\n}\n',
    'parameter_shadow': 'fn f(a: i64) -> i32 {\n    let a = 1\n    return a\n}\n',
    'missing_return': 'fn f() -> i32 {\n    let a = 1\n}\n',
    'void_return_value': 'fn f() {\n    return\n}\nfn g() -> i32 {\n    return\n}\n',
    'type_as_value': 'fn f() -> i32 {\n    return i32\n}\n',
    'logic': 'fn f(a: i32) -> bool {\n    return a and true\n}\n',
    'not_number': 'fn f(a: i32) -> bool {\n    return !a\n}\n',
    'negate_bool': 'fn f(a: bool) -> bool {\n    return -a\n}\n',
    'ordering_bool': 'fn f(a: bool, b: bool) -> bool {\n    return a < b\n}\n',
    'float_modulo': 'fn f(a: f64) -> f64 {\n    return a % 2.0\n}\n',
    'left_literal_peer': 'fn f(a: u8) -> u8 {\n    return 300 + a\n}\n',
    'float_literal_int': 'fn f() -> i32 {\n    return 1.5\n}\n',
    'int_literal_float': 'fn f() -> f32 {\n    return 2\n}\n',
    'void_binding': 'fn g() { return }\nfn f() -> i32 {\n    let a = g()\n    return 1\n}\n',
    'many_statements': 'fn f() -> i32 {\n    let a: u8 = 999\n    let b = c\n    let d: bool = 1\n    return true\n}\n',
    'str_param': 'fn f(a: str, b: str) -> bool {\n    return a == b\n}\n',
}


def driver(source, timeout=60):
    run = subprocess.run(
        [sys.executable, str(ROOT / 'uni.py'), 'run', str(DRIVER), '--backend', 'interpreter'],
        input=source.encode('ascii'), capture_output=True, cwd=ROOT, timeout=timeout,
    )
    if run.returncode != 0:
        raise AssertionError(run.stderr.decode('utf-8', 'replace'))
    out = []
    for line in run.stdout.decode().splitlines():
        parts = line.split()
        if parts and parts[0] == 'ERR':
            out.append((parts[1], int(parts[5]), int(parts[6])))
    return out


def python_check(source, timeout=60):
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / 'case.uni'
        path.write_text(source)
        run = subprocess.run(
            [sys.executable, str(ROOT / 'uni.py'), 'check', str(path)],
            capture_output=True, cwd=ROOT, timeout=timeout,
        )
    text = run.stdout.decode('utf-8', 'replace') + run.stderr.decode('utf-8', 'replace')
    return [(code, int(line), int(col)) for line, col, code in PYTHON_DIAGNOSTIC.findall(text)]


class SelfhostCheckerTests(unittest.TestCase):
    def test_cases_match_python_checker(self):
        for name, source in CASES.items():
            with self.subTest(name):
                actual = driver(source)
                self.assertFalse(any(code == 'E900' for code, _, _ in actual), actual)
                self.assertEqual(actual, python_check(source))

    def test_corpus_inside_subset_matches(self):
        files = sorted([*ROOT.glob('examples/*.uni'), *ROOT.glob('tests/pass/*.uni'),
                        *ROOT.glob('examples/invalid/*.uni')])
        compared = 0
        for path in files:
            source = path.read_bytes()
            if any(byte >= 128 for byte in source): continue
            text = source.decode('ascii')
            actual = driver(text)
            if any(code == 'E900' for code, _, _ in actual): continue
            compared += 1
            with self.subTest(str(path.relative_to(ROOT))):
                self.assertEqual(actual, python_check(text))
        self.assertGreater(compared, 0)


if __name__ == '__main__':
    unittest.main()

"""Byte-identity of the self-hosted checked numeric helpers with wasm_numeric.py."""
from pathlib import Path
import subprocess
import sys
import unittest

import wasm_numeric


ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'selfhost' / 'wasm-numeric-driver.uni'
TYPES = ['i32', 'i64', 'u8', 'u32', 'u64', 'usize', 'f32', 'f64']
ARITHMETIC = ['+', '-', '*', '/', '%']
COMPARISONS = ['==', '!=', '<', '<=', '>', '>=']
VALTYPES = {'i32': 127, 'i64': 126, 'f32': 125, 'f64': 124}


def expected_lines():
    lines = []
    def show(kind, op, code, helper):
        lines.append(f'{kind} {op} {code} {VALTYPES[helper.result]}')
        lines.extend(f'L {VALTYPES[local]}' for local in helper.locals)
        lines.extend(f'B {byte}' for byte in helper.code)
    for code, name in enumerate(TYPES, 1):
        for op, symbol in enumerate(ARITHMETIC, 1):
            if symbol == '%' and name.startswith('f'): continue
            show('A', op, code, wasm_numeric.arithmetic(symbol, name))
        for op, symbol in enumerate(COMPARISONS, 1):
            show('C', op, code, wasm_numeric.comparison(symbol, name))
    return lines


class SelfhostWasmNumericTests(unittest.TestCase):
    def test_helpers_match_python(self):
        run = subprocess.run(
            [sys.executable, str(ROOT / 'uni.py'), 'run', str(DRIVER), '--backend', 'interpreter'],
            capture_output=True, cwd=ROOT, timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        actual = [line for line in run.stdout.decode().splitlines() if not line.startswith('[')]
        self.assertEqual(actual, expected_lines())


if __name__ == '__main__':
    unittest.main()

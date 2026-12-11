"""IEEE 754 float division: identical on all four backends, never a trap.

Run: python3 -m unittest tests.test_ieee_float_division -v
"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')

CASES = (('x', 'zero', 'inf'), ('-x', 'zero', '-inf'), ('zero', 'zero', 'nan'),
         ('x', '-zero', '-inf'), ('-x', '-zero', 'inf'), ('-zero', 'zero', 'nan'),
         ('nan', 'x', 'nan'), ('x', 'nan', 'nan'), ('nan', 'zero', 'nan'),
         ('inf', 'inf', 'nan'), ('inf', 'zero', 'inf'), ('-inf', 'zero', '-inf'),
         ('inf', '-zero', '-inf'), ('x', 'inf', '0.0'), ('x', '-inf', '-0.0'),
         ('-zero', 'x', '-0.0'), ('zero', '-x', '-0.0'), ('x', 'x', '1.0'))
LITERALS = (('x / 0.0', 'inf'), ('x / -0.0', '-inf'), ('0.0 / zero', 'nan'),
            ('-x / 0.0', '-inf'), ('1.0 / 0.0', 'inf'), ('0.0 / 0.0', 'nan'))


def program():
    lines = ['fn main() {']
    for ty in ('f64', 'f32'):
        lines += [f'    let x_{ty}: {ty} = 2.5', f'    let zero_{ty}: {ty} = 0.0',
                  f'    let inf_{ty}: {ty} = x_{ty} / zero_{ty}',
                  f'    let nan_{ty}: {ty} = zero_{ty} / zero_{ty}']
        name = lambda text: ''.join(f'{part}_{ty}' if part.isalpha() else part
                                    for part in text.replace('-', '- ').split())
        for left, right, _ in CASES:
            lines.append(f'    print({name(left)} / {name(right)})')
        for body, _ in LITERALS:
            lines.append(f'    print({name(body)})')
    return '\n'.join(lines + ['}', ''])


EXPECTED = [want for _ in range(2) for want in
            [w for _, _, w in CASES] + [w for _, w in LITERALS]]


def run(source, backend):
    return subprocess.run([sys.executable, ROOT / 'uni.py', 'run', source, '--backend', backend],
                          capture_output=True, text=True, timeout=300)


@unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'needs clang and node')
class IeeeFloatDivisionTests(unittest.TestCase):
    def test_every_backend_prints_the_ieee_result(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp, 'division.uni')
            source.write_text(program())
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    result = run(source, backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.split(), EXPECTED)

    def test_integer_division_and_non_finite_casts_still_trap(self):
        bodies = ('let zero = 0 print(5 / zero)', 'let zero = 0 print(5 % zero)',
                  'let zero: f64 = 0.0 print((1.0 / zero) as i64)',
                  'let zero: f64 = 0.0 print((zero / zero) as i32)',
                  'let zero: f32 = 0.0 let one: f32 = 1.0 print((one / zero) as i64)')
        with tempfile.TemporaryDirectory() as temp:
            for index, body in enumerate(bodies):
                source = Path(temp, f'trap{index}.uni')
                source.write_text('fn main() { ' + body + ' }\n')
                for backend in BACKENDS:
                    with self.subTest(body=body, backend=backend):
                        result = run(source, backend)
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertEqual(result.stdout, '')


if __name__ == '__main__':
    unittest.main()

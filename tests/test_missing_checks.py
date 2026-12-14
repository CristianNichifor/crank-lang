"""Checks may go only where a proof holds: programs that once ran past a missing one.

Each program stops with a failure in the interpreter after printing what is
listed, and must do the same on every compiled backend, debug and release."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
BUILDS = {'native': ('--target', 'native'), 'native-release': ('--target', 'native', '--release'),
          'clang-wasm': ('--target', 'wasm'), 'clang-wasm-release': ('--target', 'wasm', '--release'),
          'direct-wasm': ('--target', 'wasm', '--wasm-backend', 'direct'),
          'direct-wasm-release': ('--target', 'wasm', '--wasm-backend', 'direct', '--release')}


class MissingCheckTests(unittest.TestCase):
    def stops(self, source, printed=b''):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'program.crk'
            path.write_text(source)
            commands = {'interpreter': [sys.executable, ROOT / 'crank', 'run', path]}
            for name, flags in BUILDS.items():
                out = Path(directory) / name
                built = subprocess.run([sys.executable, ROOT / 'crank', 'build', path, *flags, '-o', out],
                                       capture_output=True, timeout=300)
                self.assertEqual(built.returncode, 0, (name, built.stdout, built.stderr))
                commands[name] = [out / 'program'] if 'native' in name else ['node', ROOT / 'runtime/js/wasm-call.mjs', out]
            for name, command in commands.items():
                ran = subprocess.run(command, capture_output=True, timeout=120)
                with self.subTest(engine=name):
                    self.assertEqual(ran.stdout, printed, ran.stderr)
                    self.assertNotEqual(ran.returncode, 0)

    def test_a_limit_past_the_largest_usize_proves_no_step(self):
        largest = 18446744073709551615
        guards = {'if': f'if i <= {largest} {{ i += 1 }}', 'reversed': f'if {largest} >= i {{ i += 1 }}',
                  'false': f'if i > {largest} {{ return 3 }} i += 1', 'assert': f'assert(i <= {largest}) i += 1',
                  'while': f'while i <= {largest} {{ i += 1 if i == 7 {{ return i }} }}'}
        for name, guard in guards.items():
            with self.subTest(guard=name):
                self.stops(f'fn f(a: usize) -> usize {{ mut i = a {guard} return i }}\n'
                           f'fn main() {{ print(f(6)) print(f({largest})) }}', b'7\n')
        self.stops('type R { i: usize }\n'
                   f'fn f(r: mut R) -> usize {{ if r.i <= {largest} {{ r.i += 1 }} return r.i }}\n'
                   f'fn main() {{ mut r = R {{ i: {largest} }} print(f(mut r)) }}')


if __name__ == '__main__':
    unittest.main()

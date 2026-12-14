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

    def test_every_way_out_of_a_loop_ends_what_its_last_statement_proved(self):
        exits = {'continue-outer': 'while true { i = m if n == 3 { continue outer } break }',
                 'break-outer': 'while true { i = m if n == 3 { break outer } break }',
                 'break-own-label': 'i = m if n == 3 { break outer }',
                 'range': 'for q in 0..2 { i = m if n == 3 { continue outer } }',
                 'elements': 'for b in s { i = m if n == 3 { break outer } }',
                 'catch': 'while true { i = m let v = odd(n) catch { continue outer } break }',
                 'defer': 'defer set(mut i, m)'}
        for name, leave in exits.items():
            with self.subTest(exit=name):
                self.stops('''error Bad { No }
fn odd(n: i32) -> Bad!usize { if n == 3 { fail Bad.No } return 1 }
fn set(i: mut usize, m: usize) { i = m }
fn f(s: mut []u8, m: usize) {
    mut n = 0
    mut i: usize = 0
    assert(i < s.len)
    outer: while n < 3 { n += 1 ''' + leave + ''' i = 0 assert(i < s.len) }
    s[i] = 9
}
fn main() {
    mut a = [4]u8 { repeat 1 }
    f(mut a[0..], 100)
    print(a[0])
}
''')

    def test_a_limit_ends_where_the_loop_writes_what_it_limits(self):
        loop = ('''fn digit(byte: u32) -> bool { return byte >= 48 and byte <= 57 }
fn f(s: []TYPE, n: TYPE) -> TYPE {
    mut i: usize = 0
    mut k: usize = 0
    mut v: TYPE = 0
    mut d: TYPE = START
    while i < s.len and LIMIT {
        if i == 9 { break }
        BODY
        i += 1
    }
    if v < 1 { return 1 }
    return v
}
fn main() {
    mut b = [12]TYPE { repeat 57 }
    b[1] = LARGE
    print(f(b[0..], LARGE))
}
''')
        cases = {'local': ('u32', '0', 'd <= 9', 'd = n v = v * 10 + d d = 0', '4000000000'),
                 # Signed: an overflow C calls undefined let Clang drop the test of v.
                 'signed': ('i32', '0', 'd >= 0 and d <= 9', 'd = n v = v * 10 + d d = 0', '2000000000'),
                 'index': ('u32', '0', 's[k] >= 48 and s[k] <= 57', 'k = 1 v = v * 10 + (s[k] - 48) k = 0', '0'),
                 'predicate': ('u32', '48', 'digit(d)', 'd = n v = v * 10 + (d - 48) d = 48', '0')}
        for name, (kind, start, limit, body, large) in cases.items():
            with self.subTest(limit=name):
                self.stops(loop.replace('TYPE', kind).replace('START', start).replace('LIMIT', limit)
                           .replace('BODY', body).replace('LARGE', large))


if __name__ == '__main__':
    unittest.main()

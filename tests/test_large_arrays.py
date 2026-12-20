"""The code of a large array does not grow with its length, so neither does the build time."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / 'tests' / 'pass' / 'large-arrays.crk'
EXPECTED = b'''7 0 7
1536 1542 false true
1 2560 255 1024 255
-1033 -2 5
7 70000 true
-1033 1
-0.5 true 18446744073709551615 ab
3078 3
15150 299 -3
'''
# Returned by value and compared: the shape Clang took longest for, 17 s for Wasm at 4096 elements.
SOURCE = '''
fn make(v: u8) -> [LENGTH]u8 { return [LENGTH]u8 { repeat v } }
fn main() -> void {
    let a = make(3)
    let b = make(4)
    print(a[7], b[LENGTH - 1], a == b)
}
'''


def crank(*arguments, timeout=120):
    return subprocess.run([sys.executable, ROOT / 'crank', *arguments], cwd=ROOT, check=True, capture_output=True,
                          timeout=timeout)


class LargeArrayTests(unittest.TestCase):
    def test_fixture_agrees_on_four_backends(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                self.assertEqual(crank('run', '--backend', backend, FIXTURE).stdout, EXPECTED)

    def test_code_and_build_time_do_not_grow_with_the_length(self):
        sizes = {}
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            for length in (128, 8192):
                source = directory / f'a{length}.crk'
                source.write_text(SOURCE.replace('LENGTH', str(length)))
                for backend in ('clang', 'direct'):
                    out = directory / f'{backend}{length}'
                    # The limit is far above the 2 s this takes, for a loaded machine.
                    crank('build', source, '--target', 'wasm', '--wasm-backend', backend, '--release', '-o', out, timeout=45)
                    name = 'module.c' if backend == 'clang' else 'module.wasm'
                    sizes[backend, length] = (out / name).stat().st_size
        for backend in ('clang', 'direct'):
            self.assertLess(sizes[backend, 8192] - sizes[backend, 128], 500, sizes)

    def test_direct_fills_uniform_integer_literals(self):
        from tools.profiling import wasm_instruction_profile as profile
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'fills.crk'
            source.write_text("""
fn make() -> [64]u8 { return [64]u8 { repeat 255 } }
fn main() {
    let a = make()
    let b = [3]u32 { 0, 0, 0 }
    let mixed = [4]u8 { 9, 9, 9, 7 }
    let wide = [4]u16 { repeat 1 }
    print(a[0], a[63], b[2], mixed[3], wide[3])
}
""")
            result = profile.count(source)
            self.assertEqual((result['status'], result['stdout']), (0, b'255 255 0 7 1\n'))
            self.assertEqual(result['fill_bytes'], 64 + 3 * 4)

    def test_small_arrays_are_written_out(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'small.crk'
            for length, written_out in ((64, True), (65, False)):
                source.write_text(SOURCE.replace('LENGTH', str(length)))
                crank('build', source, '--target', 'native', '-o', directory)
                self.assertEqual('u_fill_' not in (Path(directory) / 'module.c').read_text(), written_out, length)


if __name__ == '__main__':
    unittest.main()

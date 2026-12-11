"""Internal !void results travel as one status word; small fallible leaves inline."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = textwrap.dedent('''\
    module scratch.try_status

    fn step(value: i32) -> !void {
        if value < 0 { return fail("negative step") }
        return
    }
    fn level(value: i32) -> !void {
        try step(value)
        try step(value - 1)
        return
    }
    fn wide(value: i32) -> !i64 {
        try level(value)
        return value as i64 * 3000000000
    }
    fn small(value: i32) -> !i32 {
        let w = try wide(value)
        return (w / 1000000000) as i32
    }
    export fn probe(value: i32) -> i32 {
        return small(value) catch -7
    }
    fn main() -> !void {
        assert_eq(probe(5), 15)
        assert_eq(probe(0), -7)
        level(-3) catch print("caught", 1)
        try level(0)
        return
    }
''')


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class TryStatusAbiTests(unittest.TestCase):
    def build(self, directory, *flags):
        source = Path(directory) / 'try_status.uni'
        source.write_text(SOURCE)
        output = Path(directory) / 'out'
        subprocess.run([sys.executable, str(ROOT / 'uni.py'), 'build', str(source), '-o', str(output),
                        '--target', 'native', *flags], check=True, capture_output=True, text=True, timeout=120)
        return output

    def test_void_results_return_one_status_word(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.build(directory)
            c = (output / 'module.c').read_text()
            self.assertIn('uni_istatus', c)
            self.assertIn('UNI_UNLIKELY(', c)
            self.assertIn('static inline __attribute__((always_inline)) __attribute__((unused)) uni_istatus', c)
            run = subprocess.run([str(output / 'program')], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout.splitlines(), ['caught 1', 'negative step'])

    def test_release_build_keeps_failure_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.build(directory, '--release')
            run = subprocess.run([str(output / 'program')], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout.splitlines(), ['caught 1', 'negative step'])


if __name__ == '__main__':
    unittest.main()

"""Small fallible leaves inline; internal !void results keep the packed result."""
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
    export extern "C" fn probe(value: i32) -> i32 {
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
TYPED = textwrap.dedent('''\
    error Low { Bad = "bad" }
    error Other { Odd = "odd" }
    error High { include Other, include Low }

    fn low(value: i32) -> Low!void {
        if value < 0 { return fail(Low.Bad) }
    }
    fn high(value: i32) -> High!i32 {
        try low(value)
        return value
    }
    fn main() { print(high(-1) catch 7) }
''')


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class TryStatusAbiTests(unittest.TestCase):
    def build(self, directory, *flags, source=SOURCE):
        text, source = source, Path(directory) / 'try_status.crk'
        source.write_text(text)
        output = Path(directory) / 'out'
        subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '-o', str(output),
                        '--target', 'native', *flags], check=True, capture_output=True, text=True, timeout=120)
        return output

    def test_small_fallible_leaves_inline(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.build(directory)
            c = (output / 'module.c').read_text()
            self.assertIn('static inline __attribute__((always_inline)) __attribute__((unused)) UNI_IRES(', c)
            run = subprocess.run([str(output / 'program')], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout.splitlines(), ['caught 1', 'negative step'])

    def test_release_build_keeps_failure_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.build(directory, '--release')
            run = subprocess.run([str(output / 'program')], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout.splitlines(), ['caught 1', 'negative step'])

    def test_mapped_error_code_is_known_to_fail(self):
        # Without it Clang keeps an inlined success value merged with the failure path.
        with tempfile.TemporaryDirectory() as directory:
            c = (self.build(directory, source=TYPED) / 'module.c').read_text()
            # wasm32 returns a struct through memory, so E!void is packed and a scalar is not.
            self.assertRegex(c, r'UNI_ERES\(uni_type_\d+\) u_function_low_')
            self.assertNotRegex(c, r'UNI_ERES\(uni_type_\d+\) u_function_high_')
            self.assertRegex(c, r'\.failed=u_v_\d+\.failed \+ 1u\};\n(?:#line.*\n)?\s*UNI_ASSUME\(u_v_\d+\.failed != 0\);')


if __name__ == '__main__':
    unittest.main()

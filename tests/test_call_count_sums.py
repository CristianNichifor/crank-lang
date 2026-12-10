"""A recursive call count drops its overflow checks; any other sum keeps them."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """module tests.call_count_sums

fn count(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    return 1 + count(depth - 1) + count(depth - 1)
}

fn seeded(depth: i32, seed: i64) -> i64 {
    if depth == 0 { return seed }
    return 1 + seeded(depth - 1, seed)
}

fn weighted(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    return 2 + weighted(depth - 1)
}

fn twice(depth: i32) -> i64 {
    if depth == 0 { return 0 }
    return 1 + twice(depth - 1) + 1
}

fn other(depth: i32) -> i64 {
    if depth == 0 { return 1 }
    return 1 + count(depth - 1)
}

fn narrow(depth: i32) -> i32 {
    if depth == 0 { return 1 }
    return 1 + narrow(depth - 1)
}

fn main() -> !void {
    with IO = IO {} {
        let input = try read_stdin()
        print(count(10), weighted(3), twice(3), other(3), narrow(3))
        mut seed: i64 = 9223372036854775806
        if input.len > 0 { seed += 1 }
        print(seeded(1, seed))
    }
    return
}
"""
WRAPPING = '= (uni_i64)((uni_u64)'


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class CallCountSumTests(unittest.TestCase):
    def test_only_the_call_count_is_unchecked(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'counts.uni')
            source.write_text(SOURCE)
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'uni.py'), 'build', str(source), '--target', 'native',
                            '--release', '--native-artifact', 'exe', '-o', str(out)],
                           check=True, capture_output=True, timeout=120)
            emitted = (out / 'module.c').read_text()
            self.assertEqual(emitted.count(WRAPPING), 2)
            self.assertGreaterEqual(emitted.count('= uni_checked_i64_add('), 6)
            self.assertIn('= uni_checked_i32_add(', emitted)
            for data, fits in ((b'', True), (b'x', False)):
                with self.subTest(data=data):
                    native = subprocess.run([str(out / 'program')], input=data, capture_output=True, timeout=30)
                    reference = subprocess.run([sys.executable, str(ROOT / 'uni.py'), 'run', str(source)],
                                               input=data, capture_output=True, timeout=60)
                    self.assertTrue(native.stdout.startswith(b'2047 7 6 8 4\n'), native.stdout)
                    self.assertEqual(native.returncode == 0, fits)
                    self.assertEqual(reference.returncode == 0, fits, reference.stderr)
                    if fits:
                        self.assertEqual(native.stdout, b'2047 7 6 8 4\n9223372036854775807\n')
                        self.assertEqual(native.stdout, reference.stdout)


if __name__ == '__main__':
    unittest.main()

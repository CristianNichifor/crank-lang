"""A release build folds an index `x - c` into the bounds check and still traps."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402

SOURCE = """module tests.index_subtract

import "base:mem"

error Error { include mem.Error }

fn put(out: mut []u8, end: usize) -> u8 {
    out[end - 1] = 7
    return out[end - 2]
}

fn main() -> Error!i32 {
    mut heap = system_allocator()
    mut scratch = try buffer(u8, mut heap, 4)
    print(put(mut scratch, 4))
    print(put(mut scratch, END))
    return 0
}
"""


@unittest.skipUnless(shutil.which('clang'), 'Clang is required')
class IndexSubtractTests(unittest.TestCase):
    def run_with(self, end, *options):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'subtract.crk')
            source.write_text(SOURCE.replace('END', str(end)))
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', '--target', 'native',
                            '--native-artifact', 'exe', *options, '-o', str(out), str(source)],
                           check=True, capture_output=True, timeout=120)
            emitted = (out / 'module.c').read_text()
            run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=60)
            interpreted = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source)],
                                         capture_output=True, timeout=120)
            return emitted, run, interpreted

    def test_in_range_index_has_no_checked_subtraction(self):
        # A build that reports trap codes keeps the two checks apart: R002, then R004.
        for options, separate in ((('--release',), False), ((), True)):
            with self.subTest(options=options):
                emitted, run, interpreted = self.run_with(2, *options)
                self.assertEqual('uni_checked_usize_sub' in emitted, separate)
                self.assertEqual(run.returncode, 0)
                self.assertEqual(run.stdout, b'0\n0\n')
                self.assertEqual(interpreted.stdout, run.stdout)

    def test_underflow_and_overrun_still_trap(self):
        # end 1: end - 2 wraps; end 0: end - 1 wraps; end 6: end - 1 overruns.
        for end, options in ((end, options) for end in (1, 0, 6) for options in ((), ('--release',))):
            with self.subTest(end=end, options=options):
                _, run, interpreted = self.run_with(end, *options)
                self.assertEqual(run.stdout, b'0\n')
                self.assertNotEqual(run.returncode, 0)
                self.assertNotEqual(interpreted.returncode, 0)


if __name__ == '__main__':
    unittest.main()

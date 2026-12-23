"""buffer.fill and buffer.extend write a long run of equal bytes with one memory.fill."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.profiling import wasm_instruction_profile as profile

ROOT = Path(__file__).resolve().parent.parent
SOURCE = '''import "base:mem"
fn run(count: usize) -> mem.Error!void {
    mut heap = system_allocator()
    BODY
}
fn main() { run(COUNT) catch assert(false) }
'''


def fill_bytes(body, count=0):
    """Bytes one run fills in bulk."""
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / 'fill.crk'
        source.write_text(SOURCE.replace('BODY', body).replace('COUNT', str(count)))
        result = profile.count(source)
    if result['status']:
        raise AssertionError(result)
    return result['fill_bytes']


class BulkFillTests(unittest.TestCase):
    def test_fixture_agrees_on_four_backends(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'test', ROOT / 'tests/pass/buffer-fill-bulk.crk',
                              '--backend', 'all'], cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_only_long_runs_of_equal_bytes_are_filled_in_bulk(self):
        def extra(value, count, constant=False):
            body = 'let out = try buffer.fill(mut heap, {}, {})\n    assert_equal(out.len, count)'
            return fill_bytes(body.format(count if constant else 'count', value), count) - fill_bytes(
                body.format(1, '9 as u8').replace('count)', '1)'), count)

        for constant in (False, True):
            with self.subTest(constant=constant):
                self.assertEqual(extra('9 as u8', 15, constant), 0)
                self.assertEqual(extra('9 as u8', 16, constant), 16)
                self.assertEqual(extra('0 as u64', 1, constant), 0)
                self.assertEqual(extra('0 as u64', 100, constant), 800)
                self.assertEqual(extra('0.0', 100, constant), 800)
                # A width above one byte is filled only when every byte is zero.
                self.assertEqual(extra('1 as u64', 100, constant), 0)
                self.assertEqual(extra('-0.0', 100, constant), 0)

    def test_extend_fills_only_the_added_elements(self):
        reserve = 'mut out = try buffer.reserve(u8, mut heap, 64)\n    '
        plain = fill_bytes(reserve + 'try buffer.extend(mut out, 2, 3)', 40)
        self.assertEqual(fill_bytes(reserve + 'try buffer.extend(mut out, count, 3)', 40) - plain, 40)


if __name__ == '__main__':
    unittest.main()

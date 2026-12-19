"""Literal counters in a slice loop drop their overflow checks only behind an entry proof."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402

SOURCE = """module tests.bounded_counters
import "core:io"

error Error { include io.Error }

fn lines(data: []u8, start: u32) -> u32 {
    mut count: u32 = start
    for byte in data {
        if byte == 10 { count += 1 }
    }
    return count
}

fn parity(data: []u8, start: u32) -> u32 {
    mut counts = [2]u32 { start, 0 }
    for byte in data {
        counts[(byte & 1) as usize] += 1
    }
    return counts[0] + counts[1]
}

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    with IO = stdio(host) {
        let input = try io.read_all(mut heap)
        print(lines(input, 7), parity(input, 7))
        print(lines(input, 4294967294))
        print(parity(input, 4294967294))
    }
    return
}
"""


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class BoundedCounterTests(unittest.TestCase):
    def test_entry_proof_keeps_overflow_trap(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'counters.crk')
            source.write_text(SOURCE)
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'native',
                            '--release', '--native-artifact', 'exe', '-o', str(out)],
                           check=True, capture_output=True, timeout=120)
            emitted = (out / 'module.c').read_text()
            self.assertEqual(emitted.count('<= (4294967295ULL - (uni_u64)'), 1)
            self.assertEqual(emitted.count('<= (4294967295ULL - u_top_'), 1)
            # Two newlines overflow the line counter; two even bytes overflow
            # the parity counter seeded one below the maximum.
            for data, lines_fit, parity_fit in ((b'\n', True, True), (b'\n\n', False, False),
                                                 (b'a', True, True), (b'', True, True)):
                with self.subTest(data=data):
                    native = subprocess.run([str(out / host_target().program_name)], input=data, capture_output=True, timeout=30)
                    reference = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source)],
                                               input=data, capture_output=True, timeout=60)
                    newlines = data.count(b'\n')
                    first = f'{7 + newlines} {7 + len(data)}\n'.encode()
                    self.assertTrue(native.stdout.startswith(first), native.stdout)
                    self.assertEqual(native.returncode == 0, lines_fit and parity_fit)
                    self.assertEqual(native.stdout, reference.stdout)
                    self.assertEqual(native.returncode == 0, reference.returncode == 0, reference.stderr)


if __name__ == '__main__':
    unittest.main()

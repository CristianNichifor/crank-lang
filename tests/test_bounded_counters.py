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

ARRAYS = ROOT / 'tests' / 'fixtures' / 'bounded-counter-arrays.crk'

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


class CounterArrayTests(unittest.TestCase):
    def test_only_fresh_literal_arrays_skip_the_maximum_scan(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.frontend.frontend import compile_source
        _, _, checker, diagnostics = compile_source(ARRAYS.read_text())
        self.assertFalse(diagnostics)
        emitted, _ = CBackend(checker).generate()
        self.assertIn('<= (18446744073709551615ULL - 7ULL) / 1ULL', emitted)
        self.assertIn('<= (4294967295ULL - 4294967293ULL) / 2ULL', emitted)
        # Both the branch and the computed loop source can change the maximum.
        self.assertEqual(emitted.count('<= (4294967295ULL - u_top_'), 2)
        self.assertNotIn('18446744073709551616ULL', emitted)


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class BoundedCounterTests(unittest.TestCase):
    def test_counter_arrays_keep_the_first_trap(self):
        run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'test', str(ARRAYS), '--backend', 'native'],
                             capture_output=True, text=True, timeout=180)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('8/8 tests passed', run.stdout)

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

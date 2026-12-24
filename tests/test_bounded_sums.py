"""A slice loop's byte sums drop their overflow checks only behind an entry proof."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c import backend  # noqa: E402
from crank_lang.backends.c.native_build import host_target  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402

SOURCE = """module tests.bounded_sums
import "core:host" as core_host
import "core:io"

error Error { include io.Error }

fn total(data: []u8, start: u32) -> u32 {
    mut sum: u32 = start
    for byte in data[0..data.len] {
        sum += byte as u32
    }
    return sum
}

fn watched(data: []u8) -> u32 {
    mut sum: u32 = 0
    for byte in data[0..data.len] {
        sum += byte as u32
        if sum > 1000 { sum = 0 }
    }
    return sum
}

fn main(host: core_host.Host) -> Error!void {
    mut heap = system_allocator()
    with IO = core_host.stdio(host) {
        let input = try io.read_all(mut heap)
        print(total(input, 7), watched(input))
        print(total(input, 4294966995))
    }
    return
}
"""


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class BoundedSumTests(unittest.TestCase):
    def test_entry_proof_keeps_overflow_trap(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'sums.crk')
            source.write_text(SOURCE)
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'native',
                            '--release', '--native-artifact', 'exe', '-o', str(out)],
                           check=True, capture_output=True, timeout=120)
            emitted = (out / 'module.c').read_text()
            self.assertEqual(emitted.count('<= (4294967295ULL - (uni_u64)'), 1)
            for data, fits in ((b'\xff', True), (b'\xff\xff', False), (b'', True)):
                with self.subTest(data=data):
                    native = subprocess.run([str(out / host_target().program_name)], input=data, capture_output=True, timeout=30)
                    reference = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', str(source)],
                                               input=data, capture_output=True, timeout=60)
                    first = f'{7 + sum(data)} {sum(data)}\n'.encode()
                    self.assertTrue(native.stdout.startswith(first), native.stdout)
                    self.assertEqual(native.returncode == 0, fits)
                    self.assertEqual(reference.returncode == 0, fits, reference.stderr)
                    if fits:
                        self.assertEqual(native.stdout, first + f'{4294966995 + sum(data)}\n'.encode())
                        self.assertEqual(native.stdout, reference.stdout)

    def test_proven_branch_adds_without_checks(self):
        # A slice-expression loop and a loop over a slice operand both get the entry proof.
        source = """module tests.bounded_sums_shapes

fn sliced(data: []u8, start: u64) -> u64 {
    mut sum: u64 = start
    for b in data[0..data.len] { sum += b as u64 }
    return sum
}

fn plain(data: []u8, start: u64) -> u64 {
    mut sum: u64 = start
    for b in data { sum += b as u64 }
    return sum
}

fn main() {
    let a = [3]u8 {255, 1, 2}
    print(sliced(a, 5), plain(a, 5))
    print(sliced(a, 18446744073709551357))
}
"""
        with TemporaryDirectory() as tmp:
            path = Path(tmp, 'shapes.crk')
            path.write_text(source)
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(path), '--target', 'native',
                            '--release', '--native-artifact', 'exe', '-o', str(out)],
                           check=True, capture_output=True, timeout=120)
            emitted = (out / 'module.c').read_text()
            proof = '<= (18446744073709551615ULL - (uni_u64)'
            self.assertEqual(emitted.count(proof), 2)
            start = emitted.index(proof)
            fallback = emitted.index('} else {', start)
            proven = emitted[start:fallback]
            self.assertNotIn('uni_checked_u64_add', proven)
            self.assertRegex(proven, r'= \(u_v_\d+ \+ u_v_\d+\);')
            self.assertIn('uni_checked_u64_add', emitted[fallback:emitted.index('return', fallback)])
            # One checked add in each fallback loop.
            self.assertEqual(emitted.count('= uni_checked_u64_add('), 2)
            run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=30)
            self.assertEqual(run.stdout, b'263 263\n18446744073709551615\n')
            self.assertEqual(run.returncode, 0)

    def test_range_loop_sums_run_unchecked_behind_an_entry_proof(self):
        def emitted(body, params='data: []u8, end: usize'):
            source = f'module probe\nexport fn probe({params}) -> u64 {{\n    mut sum: u64 = 0\n    {body}\n    return sum\n}}\n'
            with TemporaryDirectory() as tmp:
                path = Path(tmp, 'probe.crk')
                path.write_text(source)
                return backend.CBackend(checked(path)).generate()[0]

        for body, step in (
                ('for i in 0..end { sum += (data[i] as u64) * ((i % 7) as u64 + 1) }', 1785),
                ('for i in 3..end { sum += (data[i] & 15) as u64  sum += 2 }', 17),
                ('for i in 0..data.len { sum += data[i] as u64 }', 255),
                ('for i in 0..9 { sum += data[i] as u64 }', 255)):
            with self.subTest(body=body):
                self.assertIn('<= (18446744073709551615ULL - (uni_u64)u_sum_', emitted(body))
                self.assertIn(f') / {step}ULL) {{', emitted(body))
        for body in (
                'for i in 0..end { sum += i as u64 }',                       # no useful bound
                'for i in 0..end { sum += (i as u64) / 2 }',                 # an operator without a bound
                'for i in 0..end { sum += sum % 7 }',                        # reads the sum
                'for i in 0..end { sum += data[i] as u64  sum = 1 }',        # another write
                'for i in 0..end { if sum > 9 { break }  sum += 1 }',        # another statement
                'for i in 0..=end { sum += data[i] as u64 }',                # one round more than end
                'for i in 0..end { sum += data[i + end] as u64 }'):          # an addition that may wrap
            with self.subTest(body=body):
                self.assertNotIn('ULL - (uni_u64)', emitted(body))


if __name__ == '__main__':
    unittest.main()

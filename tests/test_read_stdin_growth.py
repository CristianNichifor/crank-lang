"""read_stdin past its first native slab (1 MiB), in each allocation form of the C runtime."""
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.c.backend import build
from crank_lang.tooling import alloc_profile
from tools.checks.conformance import checked

SOURCE = """import "core:host" as core_host
import "core:io"
import "base:mem"
error Error { include io.Error, include mem.ArenaError }
fn digest() -> Error!u64 using IO {
    mut heap = system_allocator()
    ARENA
    let input = try io.read_all(mut heap)
    mut sum: u64 = input.len as u64
    for byte in input { sum = int.wrapping_add(int.wrapping_mul(sum, 1099511628211), byte as u64) }
    return sum
}
fn main(host: core_host.Host) {
    with IO = core_host.stdio(host) { print(digest() catch 0) }
    print(live_allocations())
}
"""
# With an arena in the program, every allocation has a domain header. With an export,
# several threads may allocate at once, so the counts and the limit are atomic.
ARENA = 'mut scratch = try arena(mut heap, 64)\n    assert(arena_remaining(mut scratch) == 64)'
EXPORT = 'export extern "C" fn one() -> i32 { return 1 }\n'
FORMS = {'plain': ('', ''), 'arena': (ARENA, ''), 'export': ('', EXPORT), 'arena-export': (ARENA, EXPORT)}
MIB = 1 << 20


def digest(data):
    total = len(data)
    for byte in data:
        total = (total * 1099511628211 + byte) & (1 << 64) - 1
    return f'{total}\n0\n'


class ReadStdinGrowthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = random.Random(5).randbytes(2 * MIB + 4097)

    def sources(self, folder):
        for form, (arena, export) in FORMS.items():
            path = Path(folder) / f'{form}.crk'
            path.write_text(SOURCE.replace('ARENA', arena) + export)
            yield form, path

    def run_native(self, out, data):
        done = subprocess.run([str(Path(out) / host_target().program_name)], input=data, capture_output=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, b''))
        return done.stdout.decode()

    def test_bytes_and_live_allocations(self):
        with tempfile.TemporaryDirectory() as folder:
            for form, path in self.sources(folder):
                ir = checked(path)
                # Old and new slab are both charged while a limited build grows: 2 + 4 MiB.
                for limit, fits in ((None, True), (7 * MIB, True), (5 * MIB, False)):
                    out = Path(folder) / f'{form}-{limit}'
                    build(ir, out, target='native', optimize=True, **({'memory_limit': limit} if limit else {}))
                    for size in (MIB - 1, MIB, MIB + 1, len(self.data)):
                        with self.subTest(form=form, limit=limit, size=size):
                            wanted = digest(self.data[:size]) if fits or size < len(self.data) else '0\n0\n'
                            self.assertEqual(self.run_native(out, self.data[:size]), wanted)

    def test_profile_counts_each_growth(self):
        with tempfile.TemporaryDirectory() as folder:
            for form, path in self.sources(folder):
                with self.subTest(form=form):
                    got = alloc_profile.profile_native(path, Path(folder) / f'{form}-profile', self.data)
                    # Slabs of 1, 2 and 4 MiB, the last two live at once; the arena has a backing of 64 bytes.
                    extra = 1 if form.startswith('arena') else 0
                    self.assertEqual(got['totals'], {
                        'allocations': 3 + extra, 'bytes_allocated': 7 * MIB + 64 * extra, 'frees': 3 + extra,
                        'reallocs': None, 'peak_live_bytes': 6 * MIB, 'live_allocations_at_exit': 0})

    def test_a_limited_build_has_no_uncounted_growth(self):
        with tempfile.TemporaryDirectory() as folder:
            for form, path in self.sources(folder):
                for limit in (None, 7 * MIB):
                    with self.subTest(form=form, limit=limit):
                        out = Path(folder) / f'{form}-{limit}-c'
                        build(checked(path), out, target='native', emit='c', **({'memory_limit': limit} if limit else {}))
                        text = subprocess.run(['clang', '-std=c11', '-E', str(out / 'module.c')],
                                              capture_output=True, text=True, check=True, timeout=60).stdout
                        self.assertEqual('uni_resize(' in text, limit is None)


if __name__ == '__main__':
    unittest.main()
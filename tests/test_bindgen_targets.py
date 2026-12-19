"""Cross-check bindgen's ABI assumptions without target SDKs or a linker."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.tooling.bindgen import Unmapped, generate


@unittest.skipUnless(shutil.which('clang'), 'needs clang')
class BindgenTargetTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.header = Path(temporary.name) / 'counts.h'
        self.header.write_text('''struct Counts { unsigned long n; long long ticks; };
unsigned long count(unsigned long n, const struct Counts *items);
long delta(long x);
long long tick(long long value);
''')

    def generate(self, target, *flags, **options):
        return generate(self.header, flags=('--target=' + target, *flags), base=self.header.parent, **options)

    def test_target_override_controls_provenance_and_declarations(self):
        text, skipped = self.generate('aarch64-unknown-linux-gnu')
        self.assertIn('// target: aarch64-unknown-linux-gnu', text)
        self.assertIn('extern "C" fn delta(x: i64) -> i64;', text)
        self.assertIn('extern "C" fn count(n: u64, items: NullablePtr(Counts)) -> u64;', text)
        self.assertEqual(skipped, [])

    def test_wide_enum_after_a_32_bit_boundary(self):
        self.header.write_text("""enum sequence { Initial = 0xffffffffu, Following };
enum sequence next_value(enum sequence current);
""")
        for target in ('x86_64-unknown-linux-gnu', 'aarch64-unknown-linux-gnu'):
            with self.subTest(target=target):
                text, skipped = self.generate(target)
                self.assertEqual(skipped, [])
                self.assertIn('const Initial: u64 = 4294967295', text)
                self.assertIn('const Following: u64 = 4294967296', text)
                self.assertIn('extern "C" fn next_value(current: u64) -> u64;', text)

    def test_flags_cannot_silently_change_the_data_model(self):
        for target in ('x86_64-pc-windows-msvc', 'i386-unknown-linux-gnu', 'arm64-apple-macosx14.0'):
            with self.subTest(target=target), self.assertRaisesRegex(Unmapped, '64-bit Linux'):
                self.generate(target)
        with self.assertRaisesRegex(Unmapped, 'cannot verify the LP64 ABI'):
            self.generate('x86_64-unknown-linux-gnux32')
        for flag in ('-fpack-struct=1', '-fshort-enums'):
            with self.subTest(flag=flag), self.assertRaisesRegex(Unmapped, 'cannot verify the LP64 ABI'):
                self.generate('x86_64-unknown-linux-gnu', flag)

    def test_macos_distinguishes_long_and_long_long(self):
        for target in ('arm64-apple-macosx14.0', 'x86_64-apple-macosx14.0'):
            with self.subTest(target=target):
                text, skipped = self.generate(target, experimental_macos=True)
                self.assertIn('    n: usize,\n    ticks: i64,', text)
                self.assertIn('extern "C" fn count(n: usize, items: NullablePtr(Counts)) -> usize;', text)
                self.assertIn('extern "C" fn tick(value: c.LongLong) -> c.LongLong;', text)
                self.assertNotIn('fn delta(', text)
                self.assertEqual(skipped, ['delta: macOS long is distinct from int64_t'])

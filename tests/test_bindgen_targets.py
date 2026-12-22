"""Cross-check bindgen's ABI assumptions without target SDKs or a linker."""
import ntpath
from pathlib import Path, PureWindowsPath
import shutil
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.bindgen import Unmapped, generate, shown

LAYOUT = Path(__file__).resolve().parent / 'fixtures/bindgen/layout.h'
PROMOTION = LAYOUT.with_name('promotion.h')


class BindgenPaths(unittest.TestCase):
    def test_windows_provenance_round_trips_across_drives(self):
        base = PureWindowsPath('D:/project/bindings')
        for header, expected in ((base / 'api.h', 'api.h'), (PureWindowsPath('C:/sdk/api.h'), r'C:\sdk\api.h')):
            with self.subTest(header=header), patch.object(Path, 'resolve', side_effect=[header, base]), \
                    patch('crank_lang.tooling.bindgen.os') as windows:
                windows.path = ntpath
                saved = shown(header, base)
                self.assertEqual(saved, expected)
                self.assertEqual(base / saved, header)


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

    def test_numeric_field_alignment_and_layout_refusals(self):
        self.header = LAYOUT
        for target in ('x86_64-unknown-linux-gnu', 'aarch64-unknown-linux-gnu'):
            with self.subTest(target=target):
                text, skipped = self.generate(target)
                self.assertIn('''extern "C" type aligned_payload {
    marker: u8,
    align(32) count: u64,
    align(16) tail: u32,
    end: u8,
}
type AlignedPayload = aligned_payload
''', text)
                for record, function, reason in (
                    ('Packed', 'rejected', 'struct Packed uses packed layout'),
                    ('PragmaPacked', 'rejected_pragma', '#pragma pack'),
                    ('FieldPacked', 'rejected_field', 'field FieldPacked.count uses packed layout'),
                    ('RecordAligned', 'rejected_record', 'alignment attribute outside a field'),
                    ('TypeAligned', 'rejected_type', "no numeric alignment in Clang's tree"),
                    ('Overaligned', 'rejected_overaligned', 'unsupported alignment 8192'),
                    ('TypedefField', 'rejected_typedef', 'typedef AlignedCount has an alignment attribute'),
                    ('AlignedAlias', 'rejected_alias', 'typedef AlignedAlias has an alignment attribute'),
                ):
                    self.assertNotIn(f'extern "C" type {record} ', text)
                    self.assertNotIn(f'extern "C" fn {function}(', text)
                    self.assertTrue(any(line.startswith(f'{record}:') and reason in line for line in skipped), skipped)
                    self.assertTrue(any(line.startswith(f'{function}:') and reason in line for line in skipped), skipped)

    def test_filtered_layouts_survive_a_skipped_dependent_function(self):
        self.header = LAYOUT
        text, skipped = self.generate('aarch64-unknown-linux-gnu', pattern='^(rejected|read_aligned)$')
        self.assertEqual(skipped, ['rejected: struct Packed uses packed layout'])
        self.assertEqual(text.count('extern "C" type aligned_payload {'), 1)
        self.assertIn('type AlignedPayload = aligned_payload', text)
        self.assertIn('extern "C" fn read_aligned(payload: aligned_payload) -> u64;', text)

    def test_included_records_complete_only_for_successful_by_value_uses(self):
        self.header = PROMOTION
        for target in ('x86_64-unknown-linux-gnu', 'aarch64-unknown-linux-gnu'):
            with self.subTest(target=target):
                text, skipped = self.generate(target, pattern='^packet_(read|take)$')
                self.assertEqual(skipped, [])
                self.assertNotIn('extern "C" type packet;', text)
                self.assertEqual(text.count('extern "C" type packet {'), 1)
                self.assertIn('type Packet = packet', text)
                self.assertIn('fn packet_read(p: NullablePtr(Packet)) -> u64;', text)
                self.assertIn('fn packet_take(p: Packet) -> u64;', text)

                text, skipped = self.generate(target, pattern='^packet_compare$')
                self.assertEqual(skipped, [])
                self.assertNotIn('extern "C" type packet;', text)
                self.assertEqual(text.count('extern "C" type packet {'), 1)
                self.assertIn('fn packet_compare(left: NullablePtr(packet), right: packet) -> u64;', text)

                text, skipped = self.generate(target, pattern='^(packet_read|envelope_take)$')
                self.assertEqual(skipped, ["envelope_take: struct envelope has the bit field 'flag'"])
                self.assertEqual(text.count('extern "C" type packet;'), 1)
                self.assertNotIn('extern "C" type packet {', text)
                self.assertNotIn('fn envelope_take(', text)
                self.assertIn('fn packet_read(p: NullablePtr(Packet)) -> u64;', text)

    def test_windows_llp64(self):
        for target in ('x86_64-pc-windows-msvc', 'aarch64-pc-windows-msvc'):
            with self.subTest(target=target):
                text, skipped = self.generate(target)
                self.assertIn('fn tick(value: c.LongLong) -> c.LongLong;', text)
                self.assertNotIn('fn delta(', text)
                self.assertNotIn('fn count(', text)
                self.assertTrue(any('Windows long is distinct' in line for line in skipped))
                self.assertTrue(any('Windows unsigned long is distinct' in line for line in skipped))
                with self.assertRaisesRegex(Unmapped, 'cannot verify the LLP64 ABI'):
                    self.generate(target, '-fpack-struct=1')

    def test_windows_enum_range(self):
        self.header.write_text('enum small { One = 1 }; enum huge { TooWide = 1ULL << 40 };\n'
                               'enum small echo(enum small v); enum huge bad(enum huge v);\n')
        for target in ('x86_64-pc-windows-msvc', 'aarch64-pc-windows-msvc'):
            with self.subTest(target=target):
                text, skipped = self.generate(target)
                self.assertIn('const One: i32 = 1', text)
                self.assertIn('fn echo(v: i32) -> i32;', text)
                self.assertNotIn('fn bad(', text)
                self.assertNotIn('const TooWide', text)
                self.assertEqual(len(skipped), 2)

    def test_flags_cannot_silently_change_the_data_model(self):
        for target in ('i686-pc-windows-msvc', 'x86_64-w64-windows-gnu', 'i386-unknown-linux-gnu', 'arm64-apple-macosx14.0'):
            with self.subTest(target=target), self.assertRaisesRegex(Unmapped, '64-bit Linux'):
                self.generate(target)
        with self.assertRaisesRegex(Unmapped, 'cannot verify the LP64 ABI'):
            self.generate('x86_64-unknown-linux-gnux32')
        for flag in ('-fpack-struct=1', '-fpack-struct=8', '-fpack-struct=16', '-fshort-enums'):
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

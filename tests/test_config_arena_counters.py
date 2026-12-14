"""Clock-free config-arena counters: calls, validations, hashes and byte copies."""
from pathlib import Path
import tempfile
import unittest

from tools.bench import benchmark_config_arena as arena
from tools.bench import config_arena_counters as counters

ROOT = Path(__file__).resolve().parents[1]
PROBE = '''module probe

import "core:utf8"
import "core:text"
import "base:mem"

error Error { include utf8.Error, include mem.Error }

fn fill(count: usize) -> Error!Buffer(u8) {
    mut heap = system_allocator()
    mut bytes = try buffer_reserve(u8, mut heap, count)
    mut i: usize = 0
    while i < count {
        try buffer_push(mut bytes, 97 as u8)
        i += 1
    }
    return move bytes
}

fn main() -> Error!i32 {
    let bytes = try fill(5)
    try utf8.validate(view(bytes))
    try utf8.validate(view(bytes)[0..2])
    mut i: usize = 0
    while i < 3 {
        text.hash_bytes_unstable(view(bytes))
        i += 1
    }
    print("done")
    return 0
}
'''


class CounterTests(unittest.TestCase):
    def test_counts_calls_validations_hashes_and_u8_writes_by_function(self):
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / 'probe.crk'
            program.write_text(PROBE)
            raw = counters.count(ROOT, b'', program)
        self.assertEqual(bytes.fromhex(raw['stdout_hex']), b'done\n')
        self.assertEqual(raw['calls']['core.utf8.validate'], 2)
        self.assertEqual(raw['validations_by_length'], {'5': 1, '2': 1})
        self.assertEqual(raw['hashes'], {'lookup': 3})
        self.assertEqual(raw['u8_bytes_by_function'], {'probe.fill': 5})
        self.assertEqual(raw['u8_bytes_by_phase'], {'outside_parse': 5})
        self.assertEqual(raw['live'], 0)

    def test_summary_derives_per_entry_work_and_requires_the_oracle(self):
        expected = (0, b'entries 4 section-bytes 6 key-bytes 8 value-bytes 3 digest 1\n')
        raw = {'status': 0, 'stdout_hex': expected[1].hex(), 'live': 0, 'input_bytes': 99, 'steps': 7,
               'calls': {'core.map.rebuild_index': 2, 'core.map.add': 4},
               'validations_by_length': {'99': 1, '4': 8},
               'hashes': {'growth': 6, 'lookup': 8}, 'index_initial_buckets': [8],
               'u8_bytes_by_function': {}, 'u8_bytes_by_phase': {'parse_keys': 54, 'parse_values': 3}}
        summary = counters.summarize(raw, expected)
        self.assertEqual(summary['index_growths'], 2)
        self.assertEqual(summary['key_hashes'], 14)
        self.assertEqual(summary['key_hashes_in_growth'], 6)
        self.assertEqual(summary['utf8_validations_whole_input'], 1)
        self.assertEqual(summary['utf8_validations_per_insert'], 2.0)
        self.assertEqual(summary['composite_key_bytes'], 18)
        self.assertEqual(summary['key_bytes_copied_per_entry'], 13.5)
        self.assertEqual(summary['key_copies_per_composite_byte'], 3.0)
        for changed in ({'status': 1}, {'stdout_hex': b'x'.hex()}, {'live': 1}):
            with self.subTest(changed=changed), self.assertRaises(AssertionError):
                counters.summarize({**raw, **changed}, expected)

    def test_small_report_counts_match_the_oracle(self):
        wire, expected = arena.workloads()['small']
        summary = counters.summarize(counters.count(ROOT, wire), expected)
        self.assertEqual(summary['entries'], 32)
        self.assertEqual(summary['utf8_validations_whole_input'], 1)
        self.assertGreater(summary['key_bytes_copied'], 0)


if __name__ == '__main__':
    unittest.main()

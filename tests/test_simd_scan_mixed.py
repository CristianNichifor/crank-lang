"""Offline tests of the mixed scan oracle and timing protocol."""
import ctypes
import re
import unittest
from unittest.mock import Mock, patch

from tools.bench import simd_scan as scan, simd_scan_mixed as mixed, simd_scan_pairs as pairs


def simulate(address, size, ends, count, out, capacity):
    data = ctypes.string_at(address, size)
    start = 0
    for i, end in enumerate(ends):
        out[i] = len(re.match(rb"[!-~]*", data[start:end])[0])
        start = end
    return count


class MixedTests(unittest.TestCase):
    def test_exports_and_inputs(self):
        source = scan.SOURCE.read_text()
        for name in mixed.MIXED_EXPORTS:
            self.assertIn(f'export extern "C" fn {name}(data: []u8, ends: []u32, out: mut []u32) -> usize', source)
        datasets = dict(mixed.datasets(True))
        self.assertEqual(datasets, dict(mixed.datasets(True)))
        self.assertEqual(len(datasets["log-service"]), 1024)
        self.assertTrue(any(f.startswith(b"gateway ") for f in datasets["log-service"]))
        lengths = set(map(mixed.prefix_length, datasets["synthetic-tail"]))
        self.assertTrue({0, 7, 8, 15, 16, 31, 32, 63, 64, 65, 128} <= lengths)
        self.assertTrue(any(mixed.prefix_length(f) == len(f) for f in datasets["synthetic-tail"]))
        for field in mixed.edges():
            self.assertEqual(mixed.prefix_length(field), len(re.match(rb"[!-~]*", field)[0]))

    def test_balanced_pairs_and_offsets(self):
        fields = [b"", b"foo bar", b"!" * 64 + b"\x7f", b"a" * 17]
        for smoke, repeats in ((True, 4), (False, 12)):
            libraries = {side: Mock() for side in pairs.SIDES}
            for library in libraries.values():
                for name in mixed.MIXED_EXPORTS:
                    getattr(library, name).side_effect = simulate
            orders = pairs.paired_orders(mixed.MIXED_EXPORTS, repeats)
            with patch.object(mixed, "datasets", return_value=[("fixture", fields)]), \
                    patch.object(mixed.time, "perf_counter_ns", side_effect=iter(range(1000))):
                report = mixed.measure(libraries, smoke, orders)
            self.assertEqual(report["preflight_fields"], 14 * 257)
            self.assertEqual(report["orders"], orders)
            cases = report["cases"]
            self.assertEqual(tuple(c["address_mod_64"] for c in cases), scan.OFFSETS[:2] if smoke else scan.OFFSETS)
            for key in ("input_sha256", "ends_sha256", "answers_sha256"):
                self.assertEqual(len({case[key] for case in cases}), 1)
            for case in cases:
                self.assertEqual(case["eligible_for_grouped_load"], 1)
                self.assertEqual(case["stops_before_16"], 1)
                self.assertEqual(case["unterminated"], 2)
                self.assertEqual(case["visible_bytes"], 84)
                self.assertEqual(set(case["samples_ns"]), set(orders[0]))
                for samples in case["samples_ns"].values():
                    self.assertEqual(samples, [1] * repeats)
                for row in case["rows"].values():
                    self.assertEqual(row["candidate"]["ns_per_field"], 0.25)
                    self.assertEqual(row["base"]["word_over_variant"], 1)
                    self.assertEqual(row["candidate_wins"], 0)
            self.assertIn("Candidate wins over word", "\n".join(mixed.summary(report)))

    def test_separate_compiler_and_width_controls(self):
        samples = {f"{side}/{name}": [2, 4, 8, 16] for name in mixed.MIXED_EXPORTS for side in pairs.SIDES}
        samples["candidate/mixed_word"] = [5, 6, 8, 2]
        samples["candidate/mixed_128"] = [1, 2, 2, 4]
        row = mixed.compare({"fields": 4, "samples_ns": samples})["mixed_128"]
        self.assertEqual(row["paired_speedup"], 3)
        self.assertEqual(row["candidate_wins"], 4)
        self.assertEqual(row["candidate"]["word_over_variant"], 3.5)
        self.assertEqual(row["candidate"]["wins_over_word"], 3)
        self.assertEqual(row["base"]["word_over_variant"], 1)

    def test_invalid_or_stale_output_and_input_mutation_fail(self):
        for fault in ("skip", "count", "input", "ends", "swapped"):
            with self.subTest(fault=fault):
                def faulty(*args):
                    if function.call_count == 1:
                        return simulate(*args)
                    if fault == "skip":
                        return 2
                    result = simulate(*args)
                    address, _, ends, _, out, _ = args
                    if fault == "count":
                        return 1
                    if fault == "input":
                        ctypes.memset(address, 255, 1)
                    if fault == "ends":
                        ends[0] = 0
                    if fault == "swapped":
                        out[0], out[1] = out[1], out[0]
                    return result

                function = Mock(side_effect=faulty)
                with patch.object(mixed.time, "perf_counter_ns", side_effect=[0, 1]), \
                        self.assertRaisesRegex(ValueError, "bad"):
                    mixed.batch([b"abc", b"\t"], 63, {"bad": function}, [["bad"]])
                self.assertEqual(function.call_count, 2)

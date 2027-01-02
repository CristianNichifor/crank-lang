"""Check the search corpus and its process output independently of SIMD."""
import re
import unittest

from tools.bench import simd_scan_search_inputs as inputs


class SearchInputs(unittest.TestCase):
    def test_one_report_per_line_counts_characters_and_retains_cr(self):
        data = "π😀needle needle\r\nneedle\n\nx\n needle".encode()
        expected = ("corpus.txt:1:3: π😀needle needle\r\n"
                    "corpus.txt:2:1: needle\n"
                    "corpus.txt:5:2:  needle\n").encode()
        self.assertEqual(inputs.oracle(data),
                         (expected, dict(calls=3, eligible_32=0, eligible_64=0, bytes_counted=3)))

    def test_scan_range_excludes_prefix_and_unmatched_tail(self):
        data = (b"x" * 62 + b"\n" + b"y" * 64 + b"needle\n" +
                b"\n" * 64 + b"needle\n" + b"z\n" * 1024)
        stdout, coverage = inputs.oracle(data)
        self.assertEqual(coverage, dict(calls=2, eligible_32=2, eligible_64=1, bytes_counted=127))
        self.assertEqual(stdout, b"corpus.txt:2:65: " + b"y" * 64 +
                         b"needle\ncorpus.txt:67:1: needle\n")

    def test_boundary_lengths_and_exit_one_controls(self):
        cases = inputs.cases(smoke=True)
        for key in ("empty", "binary", "unmatched"):
            self.assertEqual(cases[key][1:], (b"", dict(calls=0, eligible_32=0, eligible_64=0, bytes_counted=0)))
        data, stdout, coverage = cases["boundaries"]
        self.assertFalse(data.endswith(b"\n"))
        self.assertEqual(stdout.count(b":5: "), 14)
        self.assertEqual(coverage, dict(calls=15, eligible_32=8, eligible_64=5, bytes_counted=721))
        matches = list(re.finditer(rb"(?m)^[^\n]*needle[^\n]*\n?", data))
        gaps = [match.start() - previous for match, previous in
                zip(matches, [0] + [m.end() for m in matches[:-1]], strict=True)]
        self.assertEqual(gaps, [0, 1, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129, 0])

    def test_dense_blocks_cover_both_halves_and_each_common_tail(self):
        for smoke, rows in ((True, 64), (False, 8192)):
            data, stdout, coverage = inputs.cases(smoke)["dense_blocks"]
            gaps = data.split(b"needle\n")
            self.assertEqual(gaps.pop(), b"")
            self.assertEqual(list(map(len, gaps)), list(range(64, 96)) * (rows // 32))
            self.assertEqual([gap.index(b"\n") for gap in gaps], list(range(64)) * (rows // 64))
            self.assertEqual(stdout, b"".join(f"corpus.txt:{3 * i}:1: needle\n".encode()
                                              for i in range(1, rows + 1)))
            self.assertEqual(coverage, dict(calls=rows, eligible_32=rows, eligible_64=rows,
                                            bytes_counted=sum(map(len, gaps))))

    def test_filter_cases_cover_false_endpoints_and_late_misses(self):
        for smoke, repeats in ((True, 1), (False, 128)):
            corpus = inputs.cases(smoke)
            data, stdout, coverage = corpus["collisions"]
            self.assertEqual(data.count(b"neadle"), (32 * repeats + 1) * 16)
            self.assertEqual(coverage["calls"], 32 * repeats)
            self.assertEqual([int(line.split(b":", 3)[2]) for line in stdout.splitlines()],
                             list(range(97, 129)) * repeats)
            data, stdout, coverage = corpus["absent"]
            self.assertGreater(len(data), 64)
            self.assertEqual((stdout, coverage["calls"]), (b"", 0))

    def test_timed_cases_cover_both_fallback_and_bulk_scans(self):
        for smoke in (True, False):
            cases = inputs.cases(smoke)
            self.assertLess(sum(len(cases[key][0]) for key in inputs.TIMED), 14 * 1024 * 1024)
            for key in inputs.TIMED:
                data, stdout, coverage = cases[key]
                self.assertGreater(coverage["calls"], 0)
                self.assertEqual(coverage["calls"], stdout.count(b"\n"))
                self.assertLessEqual(coverage["eligible_64"], coverage["eligible_32"])
                self.assertLessEqual(coverage["eligible_32"], coverage["calls"])
                if key in ("sparse", "streaming"):
                    self.assertEqual(coverage["eligible_64"], coverage["calls"])
                    self.assertGreater(coverage["bytes_counted"], len(data) * .95)
                elif key == "mixed":
                    self.assertTrue(0 < coverage["eligible_64"] < coverage["eligible_32"] < coverage["calls"])
                else:
                    self.assertEqual(coverage["eligible_32"], 0)

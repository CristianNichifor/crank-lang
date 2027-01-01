"""Check service names, chunk edges and failure visibility without running a program."""
import unittest

from applications.log_summary import oracle
from tools.bench import simd_scan_logs as logs


class ScanLogInputs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = logs.cases(smoke=True)

    def test_application_inputs_and_oracle(self):
        self.assertEqual(set(self.cases), {"empty", "malformed", "boundaries", "small", "cache", "streaming",
                                           "short", "mixed", "extended"})
        self.assertEqual(self.cases["empty"], (b"", oracle.summary(b"")))
        for name, count in (("small", 16), ("cache", 1024), ("streaming", 16384)):
            data, stdout = self.cases[name]
            self.assertEqual(data.count(b"\n"), count)
            self.assertTrue(self.cases["streaming"][0].startswith(data))
            self.assertEqual(stdout, oracle.summary(data))
            self.assertEqual(logs.eligibility(data)["eligible_64"], 0)

    def test_matched_messages_share_services_and_oracle(self):
        short, mixed, extended = (self.cases[name][0] for name in logs.MESSAGE_CASES)
        self.assertEqual(short + b"\n", self.cases["cache"][0])
        self.assertEqual(len({self.cases[name][1] for name in logs.MESSAGE_CASES}), 1)
        for a, b, c in zip(short.split(b"\n"), mixed.split(b"\n"), extended.split(b"\n"), strict=True):
            self.assertIn(b, (a, c))
            self.assertTrue(c.startswith(a))
        lengths = [len(line) % 64 for line in extended.split(b"\n")]
        self.assertGreater(len(set(lengths)), 32)
        a, b, c = map(logs.eligibility, (short, mixed, extended))
        self.assertEqual(a["calls"], b["calls"])
        self.assertEqual(b["calls"], c["calls"])
        self.assertEqual(a["eligible_64"], 0)
        self.assertTrue(0 < b["eligible_64"] < c["eligible_64"])
        self.assertGreaterEqual(c["eligible_64"] / c["calls"], 0.99)

    def test_suffix_begins_at_service_and_excludes_lf_but_keeps_cr(self):
        prefix = b" \t" + logs.PREFIX + b"\t  "
        data = b"\n".join((prefix + b"x" * 63, prefix + b"x" * 63 + b"\r",
                            prefix + b"\x80" * 64, prefix, b"wrong time " + b"x" * 90,
                            prefix + b"a" * 65536, prefix + b"x" * 64))
        self.assertEqual(logs.eligibility(data), {"calls": 5, "eligible_64": 3, "max_remaining": 64})
        self.assertEqual(logs.eligibility(b"")["calls"], 0)

    def test_all_stop_positions_run_with_an_available_block(self):
        data, stdout = self.cases["boundaries"]
        self.assertFalse(data.endswith(b"\n"))
        offsets, names = set(), set()
        for line in data.split(b"\n"):
            start = line.index(logs.PREFIX) + len(logs.PREFIX)
            offsets.add(start % 64)
            self.assertGreaterEqual(len(line) - start, 64)
            names.add(line[start:].split()[0])
        self.assertEqual(offsets, set(range(64)))
        self.assertEqual(names, {b"a" * n for n in range(1, 66)} | {b"b" * n + b"\x80" for n in range(64)})
        self.assertIn(b"a" * 64, stdout)
        self.assertNotIn(b"a" * 65, stdout)
        self.assertIn(b"malformed lines: 520\n", stdout)

    def test_error_order_and_line_reader_edges(self):
        data, stdout = self.cases["malformed"]
        self.assertEqual([len(line) for line in data.split(b"\n")[4:6]], [65535, 65536])
        self.assertIn(b"gateway", stdout)
        self.assertTrue(stdout.endswith(
            b"malformed lines: 5\n"
            b"  line 1: service is not 1 to 64 printable characters\n"
            b"  line 2: service is not 1 to 64 printable characters\n"
            b"  line 3: duration is missing\n"
            b"  line 4: message is missing\n"
            b"  line 6: line too long\n"))

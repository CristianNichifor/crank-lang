from pathlib import Path
import tempfile
import unittest

from scripts import bench_cachegrind as cg

SAMPLE = """desc: --I1=32768,8,64 --D1=32768,8,64 --LL=8388608,16,64
cmd: ./program
events: Ir I1mr ILmr Dr D1mr DLmr Dw D1mw DLmw Bc Bcm Bi Bim
fl=???
fn=main
1 10 1 1 4 2 1 3 1 1 2 1 0 0
summary: 1000000 10 5 400000 2000 300 200000 1000 100 50000 700 10 3
"""


def metrics(ir):
    return {'instructions': ir, 'd1_misses': 0, 'll_misses': 0, 'branch_mispredicts': 0}


def results(rows):
    out = {}
    for workload, key, base, candidate in rows:
        out.setdefault(workload, {})[key] = {'base': metrics(base), 'candidate': metrics(candidate)}
    return out


class ParseTests(unittest.TestCase):
    def test_summary_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cachegrind.out'
            path.write_text(SAMPLE)
            parsed = cg.parse_cachegrind(path)
        self.assertEqual(parsed['instructions'], 1000000)
        self.assertEqual(parsed['d1_misses'], 2000 + 1000)
        self.assertEqual(parsed['ll_misses'], 5 + 300 + 100)
        self.assertEqual(parsed['branch_mispredicts'], 700 + 3)

    def test_missing_summary_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cachegrind.out'
            path.write_text('events: Ir\n')
            with self.assertRaises(ValueError):
                cg.parse_cachegrind(path)


class GateTests(unittest.TestCase):
    def test_threshold_edges(self):
        cases = {
            1000000: False,  # equal
            999000: False,   # faster
            1001000: False,  # exactly +0.1% is allowed
            1001001: True,   # one instruction over
            1100000: True,
        }
        for candidate, fails in cases.items():
            with self.subTest(candidate=candidate):
                offenders = cg.gate(results([('nbody', 'unified-release', 1000000, candidate)]))
                self.assertEqual(bool(offenders), fails)

    def test_c_port_is_never_gated(self):
        self.assertEqual(cg.gate(results([('nbody', 'c', 1000, 5000)])), [])

    def test_misses_are_report_only(self):
        rows = results([('packets', 'unified-release', 1000, 1000)])
        rows['packets']['unified-release']['candidate'].update(
            d1_misses=10**6, ll_misses=10**6, branch_mispredicts=10**6)
        self.assertEqual(cg.gate(rows), [])

    def test_zero_base(self):
        self.assertEqual(cg.gate(results([('w', 'unified-release', 0, 0)])), [])
        self.assertEqual(len(cg.gate(results([('w', 'unified-release', 0, 1)]))), 1)

    def test_message_lists_every_offender(self):
        offenders = cg.gate(results([
            ('nbody', 'unified-release', 1000, 1100),
            ('packets', 'unified-release', 1000, 1000),
            ('word-count', 'unified-release', 2000, 2010),
            ('word-count', 'c', 1000, 9000),
        ]))
        self.assertEqual([(w, k) for w, k, *_ in offenders],
                         [('nbody', 'unified-release'), ('word-count', 'unified-release')])
        message = cg.gate_message(offenders)
        self.assertIn('nbody/unified-release: 1,000 -> 1,100 (+10.000%)', message)
        self.assertIn('word-count/unified-release: 2,000 -> 2,010 (+0.500%)', message)
        self.assertNotIn('packets', message)
        self.assertNotIn('/c:', message)

    def test_custom_threshold(self):
        rows = results([('nbody', 'unified-release', 1000, 1005)])
        self.assertEqual(cg.gate(rows, 0.01), [])
        self.assertEqual(len(cg.gate(rows, 0.001)), 1)


if __name__ == '__main__':
    unittest.main()

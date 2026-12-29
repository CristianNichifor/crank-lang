import contextlib
import io
import json
from pathlib import Path
import tempfile
from fractions import Fraction
from types import SimpleNamespace
import unittest
from unittest import mock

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


class ReleaseCommandTests(unittest.TestCase):
    def test_base_tree_keeps_its_flags_and_uses_the_current_output_path(self):
        dest = Path('out/expressions')
        flags = ['python', 'crank', 'build', 'main.crk', '--target', 'native', '--release']
        previous = [*flags, '-o', 'out/expressions/previous']
        commands = {'previous': previous, 'debug': flags[:-1],
                    'wasm': ['crank', 'build', '--target', 'wasm', '--release'],
                    'blood': ['blood', 'build', '--release', 'main']}
        self.assertEqual(cg.release_command(commands, dest), [*flags, '-o', str(dest / 'crank')])
        self.assertEqual(previous[-1], 'out/expressions/previous')
        with self.assertRaises(SystemExit):
            cg.release_command(dict(commands, duplicate=previous), dest)
        del commands['previous']
        with self.assertRaises(SystemExit):
            cg.release_command(commands, dest)
        current = [*flags, '-o', str(dest / 'crank')]
        self.assertEqual(cg.release_command(dict(commands, crank=current), dest), current)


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
                offenders = cg.gate(results([('nbody', 'crank', 1000000, candidate)]))
                self.assertEqual(bool(offenders), fails)

    def test_c_port_is_never_gated(self):
        self.assertEqual(cg.gate(results([('nbody', 'c', 1000, 5000)])), [])

    def test_misses_are_report_only(self):
        rows = results([('packets', 'crank', 1000, 1000)])
        rows['packets']['crank']['candidate'].update(
            d1_misses=10**6, ll_misses=10**6, branch_mispredicts=10**6)
        self.assertEqual(cg.gate(rows), [])

    def test_zero_base(self):
        self.assertEqual(cg.gate(results([('w', 'crank', 0, 0)])), [])
        self.assertEqual(len(cg.gate(results([('w', 'crank', 0, 1)]))), 1)

    def test_message_lists_every_offender(self):
        offenders = cg.gate(results([
            ('nbody', 'crank', 1000, 1100),
            ('packets', 'crank', 1000, 1000),
            ('word-count', 'crank', 2000, 2010),
            ('word-count', 'c', 1000, 9000),
        ]))
        self.assertEqual([(w, k) for w, k, *_ in offenders],
                         [('nbody', 'crank'), ('word-count', 'crank')])
        message = cg.gate_message(offenders)
        self.assertIn('nbody/crank: 1,000 -> 1,100 (+10.000%)', message)
        self.assertIn('word-count/crank: 2,000 -> 2,010 (+0.500%)', message)
        self.assertNotIn('packets', message)
        self.assertNotIn('/c:', message)

    def test_custom_threshold(self):
        rows = results([('nbody', 'crank', 1000, 1005)])
        self.assertEqual(cg.gate(rows, 0.01), [])
        self.assertEqual(len(cg.gate(rows, 0.001)), 1)


def builds(workload, crank, c):
    return {workload: {'crank': {'base': metrics(crank), 'candidate': metrics(crank)},
                       'c': {'base': metrics(c), 'candidate': metrics(c)}}}


class AgainstCTests(unittest.TestCase):
    def test_limit_edges(self):
        for crank, fails in ((1000000, False), (1250000, False), (1250001, True)):
            with self.subTest(crank=crank):
                [row] = cg.against_c(builds('kv', crank, 1000000))
                self.assertEqual(row[5], fails)

    def test_kv_is_gated_at_the_starter_bar(self):
        self.assertEqual(cg.MAX_C_RATIO['kv'], Fraction(5, 4))
        self.assertIn('kv', cg.WORKLOADS)

    def test_a_workload_without_a_limit_is_report_only(self):
        [row] = cg.against_c(builds('nbody', 10**7, 1000))
        self.assertEqual((row[4], row[5]), (None, False))

    def test_the_ratio_uses_the_candidate(self):
        rows = builds('kv', 1000, 1000)
        rows['kv']['crank']['base'] = metrics(10**6)
        [row] = cg.against_c(rows)
        self.assertEqual((row[3], row[5]), (1.0, False))

    def test_message_names_the_program_and_limit(self):
        message = cg.against_c_message(cg.against_c(builds('kv', 1300, 1000)))
        self.assertIn('kv: 1,300 against 1,000 (1.3000x, limit 1.25x)', message)


BASE = 'a' * 40
ROW = f'0.30% [expressions/crank {BASE}] one nop per call'


class AcceptedTests(unittest.TestCase):
    def offenders(self, text, base, workload, candidate):
        rows = results([(workload, 'crank', 1000000, candidate)])
        return cg.gate(rows, accepted=cg.accepted_rises(text, base))

    def test_accepted_row_passes_up_to_its_percent(self):
        self.assertEqual(self.offenders(ROW, BASE, 'expressions', 1003000), [])
        self.assertEqual(len(self.offenders(ROW, BASE, 'expressions', 1003001)), 1)

    def test_another_base_or_program_fails(self):
        for base in ('b' * 40, BASE[:12], None):
            with self.subTest(base=base):
                self.assertEqual(len(self.offenders(ROW, base, 'expressions', 1002800)), 1)
        self.assertEqual(len(self.offenders(ROW, BASE, 'packets', 1002800)), 1)

    def test_a_row_never_lowers_the_limit(self):
        self.assertEqual(self.offenders(ROW.replace('0.30', '0.05'), BASE, 'expressions', 1001000), [])

    def test_comments_and_blank_lines_are_ignored(self):
        self.assertEqual(cg.accepted_rises(f'# {ROW}\n\n', BASE), {})

    def test_malformed_rows_are_errors_for_every_base(self):
        bad = (f'0.30% [expressions/crank {BASE}]', f'0.30% [expressions/crank {BASE}]  ',
               f'0% [expressions/crank {BASE}] reason', f'-1% [expressions/crank {BASE}] reason',
               f'nan% [expressions/crank {BASE}] reason', '0.30% [expressions/crank] reason',
               f'0.30% [expressions/crank {BASE[:12]}] reason', '0.30% reason',
               f'0.30% [unknown/crank {BASE}] reason', f'0.30% [expressions/c {BASE}] reason')
        for line in bad:
            for base in (BASE, 'b' * 40):
                with self.subTest(line=line, base=base), self.assertRaises(SystemExit):
                    cg.accepted_rises(line, base)
        with self.assertRaises(SystemExit):
            cg.accepted_rises(f'{ROW}\n{ROW}', BASE)

    def test_the_committed_file_is_well_formed(self):
        cg.accepted_rises((cg.ROOT / cg.ACCEPTED).read_text(), None)

    def report(self, base_commit, candidate, workload='expressions', c_count=1000000):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file = root / cg.ACCEPTED
            file.parent.mkdir(parents=True)
            file.write_text(ROW + '\n')
            for arm in ('base', 'candidate'):
                (root / arm).mkdir()
                (root / arm / 'manifest.json').write_text(json.dumps({'size': 'medium', 'workloads': {workload: {}}}))

            def count(tree, workload, key, expected, out):
                if key == 'c':
                    return out, metrics(c_count)
                return out, metrics(candidate if tree.name == 'candidate' else 1000000)

            args = SimpleNamespace(base=root / 'base', candidate=root / 'candidate', out=root,
                                   base_commit=base_commit, max_instruction_increase=cg.MAX_INSTRUCTION_INCREASE)
            failed = False
            with mock.patch.object(cg, 'ROOT', root), mock.patch.object(cg, 'run_cachegrind', count), \
                    mock.patch.object(cg.subprocess, 'run', return_value=SimpleNamespace(stdout='', stderr='')), \
                    contextlib.redirect_stdout(io.StringIO()):
                try:
                    cg.cachegrind(args)
                except SystemExit:
                    failed = True
            return failed, (root / 'cachegrind.md').read_text()

    def test_report_prints_the_accepted_row(self):
        failed, text = self.report(BASE, 1002800)
        self.assertFalse(failed)
        self.assertIn(f'- {ROW} (measured +0.280%)', text)
        failed, text = self.report(BASE, 1003100)
        self.assertTrue(failed)
        self.assertIn(f'- {ROW} (measured +0.310%)', text)
        failed, text = self.report('b' * 40, 1002800)
        self.assertTrue(failed)
        self.assertNotIn(ROW, text)

    def test_report_gates_kv_against_its_c_port(self):
        failed, text = self.report(None, 1000000, 'kv', 800000)
        self.assertFalse(failed)
        self.assertIn('| kv | 1,000,000 | 800,000 | 1.2500x | 1.25x |', text)
        failed, text = self.report(None, 1000000, 'kv', 799999)
        self.assertTrue(failed)
        self.assertIn('1.25x **FAILED**', text)
        failed, text = self.report(None, 1000000, 'expressions', 100)
        self.assertFalse(failed)
        self.assertIn('| report only |', text)


if __name__ == '__main__':
    unittest.main()

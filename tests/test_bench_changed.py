import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bench_changed


class SelectionTests(unittest.TestCase):
    def test_paths_select_covering_suites(self):
        cases = {
            ('semantic_session.py',): {'compile', 'edit-reuse'},
            ('direct_wasm_memory.py',): {'compile', 'direct-wasm', 'config-arena'},
            ('core/map.uni',): {'compile', 'direct-wasm', 'clang-wasm', 'config-arena'},
            ('backend_ops.py',): {'compile', 'clang-wasm', 'config-arena'},
            ('frontend.py',): {'compile', 'edit-reuse', 'direct-wasm', 'clang-wasm'},
            ('docs/CI.md', 'tests/test_map.py'): set(),
        }
        for changed, expected in cases.items():
            with self.subTest(changed=changed):
                self.assertEqual(set(bench_changed.select(list(changed))), expected)

    def test_explicit_suites_override_selection_and_are_checked(self):
        self.assertEqual(bench_changed.select(['docs/CI.md'], ['edit-reuse']), ['edit-reuse'])
        with self.assertRaises(ValueError):
            bench_changed.select([], ['nope'])

    def test_render_marks_differing_evidence(self):
        text = bench_changed.render(
            [{'suite': 'compile', 'metric': 'm', 'base': 2.0, 'candidate': 1.0, 'ratio': 0.5, 'pairs': 3}],
            [{'suite': 'compile', 'key': 'k', 'base': 'a', 'candidate': 'b', 'same': False}])
        self.assertIn('0.500', text)
        self.assertIn('NO', text)


class EditReuseTests(unittest.TestCase):
    def test_both_arms_compile_the_same_workload_path(self):
        seen = []

        def fake_run(command, cwd, env=None, timeout=900):
            request, response = Path(command[-2]), Path(command[-1])
            seen.append(json.loads(request.read_text())['work_dir'])
            response.write_text(json.dumps({'samples': []}))

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(bench_changed, '_run', fake_run):
            for arm in ('base', 'candidate'):
                work = Path(directory) / 'edit-reuse' / arm
                work.mkdir(parents=True)
                bench_changed.probe_edit_reuse(Path(directory), work)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])


class ConfigCountTests(unittest.TestCase):
    def test_structural_counts_become_evidence(self):
        counts = {'baseline': {'input': 'small', 'summary': {'key_hashes': 10, 'entries': 4}},
                  'candidate': {'input': 'small', 'summary': {'key_hashes': 8, 'entries': 4}}}
        evidence = {item['key']: item for item in bench_changed.config_counts_evidence(counts)}
        self.assertEqual(evidence['small key_hashes']['base'], 10)
        self.assertFalse(evidence['small key_hashes']['same'])
        self.assertTrue(evidence['small entries']['same'])
        self.assertEqual(bench_changed.config_counts_evidence({}), [])


class CountGateTests(unittest.TestCase):
    def evidence(self, base, cand, key='direct executed total'):
        return [{'suite': 'direct-wasm', 'key': key, 'base': base, 'candidate': cand, 'same': base == cand}]

    def test_only_executed_counts_past_the_limit_regress(self):
        self.assertEqual(len(bench_changed.count_regressions(self.evidence(1000, 1011), 1)), 1)
        self.assertEqual(bench_changed.count_regressions(self.evidence(1000, 1010), 1), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence(1000, 900), 1), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence('a', 'b', 'direct module.wasm'), 1), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence(1000, 2000), None), [])
        self.assertEqual(bench_changed.count_regressions(self.evidence(40, 52, 'direct executed store'), 1), [])

    def test_markdown_marks_the_regression(self):
        evidence = self.evidence(1000, 1100)
        report = {'base': 'a' * 40, 'candidate': 'b' * 40, 'suites': ['direct-wasm'], 'samples': 5,
                  'loadavg_before': (1.0, 1.0, 1.0), 'loadavg_after': (1.0, 1.0, 1.0), 'evidence': evidence,
                  'rows': [{'suite': 'direct-wasm', 'metric': 'direct borrowing guest ms', 'base': 2.0,
                            'candidate': 1.0, 'ratio': 0.5, 'pairs': 5}]}
        text = bench_changed.render_markdown(report, bench_changed.count_regressions(evidence, 1))
        self.assertIn('REGRESSED', text)
        self.assertIn('0.500', text)


if __name__ == '__main__':
    unittest.main()

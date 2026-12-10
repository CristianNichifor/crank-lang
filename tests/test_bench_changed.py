from pathlib import Path
import sys
import unittest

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


if __name__ == '__main__':
    unittest.main()

"""Competitor measurements must use validated inputs and binaries."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import competitor_counts as counts


class CompetitorCounts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.keys = (*counts.bp.NATIVE, 'zig')
        self.base = self.root / 'packets'
        for key in self.keys:
            path = counts.bp.artifact(self.base, key)
            path.parent.mkdir(parents=True)
            path.write_bytes(key.encode())
        self.case = counts.bp.Case('small', b'input', b'expected')
        self.manifest = {
            'complete': True, 'system': {'zig_available': True},
            'inputs': {'packets': {'small': self.case.metadata()}},
            'workloads': {'packets': {'artifacts': counts.bp.artifact_inventory(self.base, self.keys)}}}
        generator = patch.dict(counts.bp.GENERATORS, {'packets': lambda: [self.case]})
        generator.start()
        self.addCleanup(generator.stop)

    def test_incomplete_validation_is_rejected(self):
        self.manifest['complete'] = False
        with self.assertRaisesRegex(ValueError, 'completion'):
            counts.measure(self.root, self.manifest, 'small', 1)

    def test_only_validated_ports_run_when_zig_was_unavailable(self):
        self.manifest['system']['zig_available'] = False
        counts.bp.artifact(self.base, 'zig').unlink()
        with patch.object(counts, 'count', return_value=42):
            rows = counts.measure(self.root, self.manifest, 'small', 1)['packets']
        self.assertEqual(tuple(rows), counts.bp.NATIVE)

    def test_samples_preserve_outliers(self):
        with patch.object(counts, 'count', side_effect=[2, 90, 1] * len(self.keys)):
            rows = counts.measure(self.root, self.manifest, 'small', 3)['packets']
        self.assertEqual(tuple(rows), self.keys)
        for row in rows.values():
            self.assertEqual(row['instructions'], [2, 90, 1])
            self.assertEqual(row['median'], 2)

    def test_changed_binary_or_input_prevents_measurement(self):
        with patch.object(counts, 'count') as measure:
            self.manifest['inputs']['packets']['small']['bytes'] += 1
            with self.assertRaisesRegex(ValueError, 'validated'):
                counts.measure(self.root, self.manifest, 'small', 1)
            self.manifest['inputs']['packets']['small'] = self.case.metadata()
            counts.bp.artifact(self.base, 'zig').write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'artifact changed'):
                counts.measure(self.root, self.manifest, 'small', 1)
            measure.assert_not_called()

    def test_each_sample_checks_output_and_requires_ir(self):
        (self.root / 'input').write_bytes(self.case.data)
        with patch.object(counts.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b'wrong'
            with self.assertRaisesRegex(ValueError, 'expected'):
                counts.count('program', self.case, self.root)
            run.return_value.stdout = self.case.stdout
            with patch.object(counts, 'parse_cachegrind', return_value={'instructions': 0}):
                with self.assertRaisesRegex(ValueError, 'missing instruction count'):
                    counts.count('program', self.case, self.root)

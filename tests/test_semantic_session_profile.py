"""Focused contracts for semantic-session compiler phase profiling."""
import json
from collections import Counter
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.profiling import profile_semantic_session as profile


ROOT = Path(__file__).resolve().parents[1]


class SemanticSessionProfileTests(unittest.TestCase):
    def test_tiny_strict_bootstrap_profile_has_four_requests_and_no_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'profile'
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'),
                 str(ROOT / 'tools/profiling/profile_semantic_session.py'), '--output-dir', str(output),
                 '--lines', '40', '--modules', '2'],
                cwd=ROOT, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads((output / 'profile.json').read_text())
            self.assertEqual([r['scenario'] for r in report['receipts']],
                             ['cold', 'unchanged', 'leaf-body', 'public-interface'])
            self.assertEqual([r['cache_after'] for r in report['receipts']], [
                {'hits': 0, 'misses': 1, 'size': 1},
                {'hits': 1, 'misses': 1, 'size': 1},
                {'hits': 1, 'misses': 2, 'size': 1},
                {'hits': 1, 'misses': 3, 'size': 1},
            ])
            for receipt in report['receipts']:
                self.assertEqual(receipt['fresh_ir_sha256'], receipt['candidate_ir_sha256'])
                self.assertEqual(receipt['pins_before'], receipt['pins_after'])
                profile_json = json.loads(Path(receipt['profile']).read_text())
                self.assertEqual(profile_json['status'], 'complete')
                phase_counts = Counter(event['phase'] for event in profile_json['events'])
                self.assertEqual(phase_counts['semantic session request'], 1)
                self.assertEqual(phase_counts['semantic session runtime identity'], 4)
                self.assertEqual(phase_counts['semantic session discovery'], 1)
                self.assertEqual(phase_counts['semantic session dependency manifest'], 2)
                self.assertEqual(phase_counts['semantic session dependency key'], 1)
                self.assertEqual(phase_counts['semantic session miss checking/lowering'],
                                 0 if receipt['scenario'] == 'unchanged' else 1)
                self.assertEqual(phase_counts['semantic session snapshot copy'],
                                 0 if receipt['scenario'] == 'unchanged' else 1)
                self.assertEqual(phase_counts['semantic session hit return copy'],
                                 1 if receipt['scenario'] == 'unchanged' else 0)
                self.assertEqual(phase_counts['semantic session publication'], 1)
                phases = set(phase_counts)
                self.assertIn('semantic session discovery', phases)
                self.assertIn('semantic session dependency manifest', phases)
                self.assertIn('semantic session request', phases)
                self.assertNotIn('Clang Wasm compile/link', phases)
            cold = json.loads((output / 'profiles/cold.json').read_text())
            warm = json.loads((output / 'profiles/unchanged.json').read_text())
            cold_phases = {event['phase'] for event in cold['events']}
            warm_phases = {event['phase'] for event in warm['events']}
            self.assertEqual(Counter(event['phase'] for event in cold['events'])[
                             'semantic session miss checking/lowering'], 1)
            self.assertEqual(Counter(event['phase'] for event in cold['events'])[
                             'semantic session snapshot copy'], 1)
            self.assertEqual(Counter(event['phase'] for event in warm['events'])[
                             'semantic session hit return copy'], 1)
            self.assertIn('semantic session miss checking/lowering', cold_phases)
            self.assertIn('semantic session snapshot copy', cold_phases)
            self.assertIn('semantic session hit return copy', warm_phases)
            self.assertNotIn('semantic session miss checking/lowering', warm_phases)
            self.assertNotIn('semantic session snapshot copy', warm_phases)

    def test_module_profile_verifies_joined_ir_outside_each_request(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "module"
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
                 str(ROOT / "tools/profiling/profile_semantic_session.py"), "--output-dir", str(output),
                 "--lines", "40", "--modules", "2", "--module"],
                cwd=ROOT, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads((output / "profile.json").read_text())
            self.assertEqual(report["format"], profile.MODULE_FORMAT)
            rows = report["receipts"]
            self.assertEqual([row["scenario"] for row in rows], list(profile.SCENARIOS))
            for row in rows:
                self.assertEqual(row["ir_verification"], "program_join.verify")
                self.assertIsNone(row["module_stats"]["fallback"])
                self.assertNotIn("cache_after", row)
                self.assertEqual(row["pins_before"], row["pins_after"])
                trace = json.loads(Path(row["profile"]).read_text())
                phases = [event["phase"] for event in trace["events"]]
                self.assertEqual(phases.count("module lowering request"), 1)
                self.assertNotIn("semantic session request", phases)
            self.assertEqual(rows[0]["module_stats"]["reused"], 0)
            self.assertEqual(rows[1]["module_stats"]["checked"], 0)
            self.assertEqual(rows[1]["module_stats"]["reused"], rows[0]["module_stats"]["checked"])
            self.assertGreater(rows[2]["module_stats"]["reused"], 0)
            self.assertGreater(rows[2]["module_stats"]["checked"], 0)

    def test_strict_bootstrap_rejection_happens_before_output_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / 'profile'
            with self.assertRaisesRegex(RuntimeError, 'strict source bootstrap'):
                profile.run(destination)
            self.assertFalse(destination.exists())

    def test_output_refusal_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            destination = Path(directory) / 'existing'
            destination.mkdir()
            (destination / 'sentinel').write_text('keep')
            client = directory / 'client.py'
            client.write_text(
                'from tools.profiling import profile_semantic_session\n'
                f'profile_semantic_session.run({str(destination)!r})\n')
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(client)],
                cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('absent or empty', result.stderr)
            self.assertEqual((destination / 'sentinel').read_text(), 'keep')

    def test_generated_workload_drift_fails_closed_without_top_level_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            destination = directory / 'profile'
            client = directory / 'client.py'
            client.write_text(
                'from pathlib import Path\n'
                'from tools.profiling import profile_semantic_session as profile\n'
                'original = profile.scaling.inventory\n'
                'calls = 0\n'
                'def inventory(root):\n'
                '    global calls\n'
                '    calls += 1\n'
                '    if calls == 2:\n'
                "        source = next(Path(root).rglob('*.crk'))\n"
                "        source.write_text(source.read_text() + '\\n// drift\\n')\n"
                '    return original(root)\n'
                f'profile.scaling.inventory = inventory\nprofile.run({str(destination)!r}, lines=40, modules=2)\n')
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(client)],
                cwd=ROOT, capture_output=True, text=True, timeout=90)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('source changed during profile', result.stderr)
            self.assertFalse((destination / 'profile.json').exists())
            self.assertFalse(any((destination / 'receipts').glob('*.json')))


if __name__ == '__main__':
    unittest.main()

"""Look up the diagnostic at a real source location and preserve command isolation."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import crank
from crank_lang.tooling import diagnostic_explanations as explanations

ROOT = Path(__file__).resolve().parents[1]


def cli(*args):
    with tempfile.TemporaryDirectory() as folder:
        return subprocess.run([sys.executable, ROOT / 'crank', *args], cwd=folder,
                              text=True, capture_output=True, timeout=60)


class ExplanationTests(unittest.TestCase):
    def test_item_documentation_repairs(self):
        for code, hint in [('E820', '///'), ('E821', 'visibility'), ('E822', 'constant')]:
            with self.subTest(code=code):
                result = cli('--explain', code, '--json')
                self.assertEqual(result.returncode, 0, result.stderr)
                entry = json.loads(result.stdout)
                self.assertIn(hint, entry['suggestion'])
                self.assertTrue((ROOT / entry['reference']).is_file())

    def test_from_split_failure_to_explanation(self):
        failed = cli('check', '--json', ROOT / 'tests/reject/views-split-mut-local-whole.crk')
        self.assertEqual(failed.returncode, 1, failed.stderr)
        code = json.loads(failed.stdout)['issues'][0]['code']
        self.assertEqual(code, 'E172')
        result = cli('--explain', code, '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        entry = json.loads(result.stdout)
        self.assertTrue(entry['ok'])
        self.assertEqual(entry['schema'], 'crank.diagnostic_explanation')
        self.assertEqual(entry['version'], 1)
        self.assertEqual(entry['code'], code)
        self.assertIn('split', entry['suggestion'])
        self.assertIn('join', entry['suggestion'])
        self.assertEqual(entry['reference'], 'docs/reference/stored-views.md')

    def test_text_and_json_show_the_same_guidance(self):
        text = cli('--explain', 'e160')
        data = cli('--explain=E160', '--json')
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertEqual(data.returncode, 0, data.stderr)
        entry = json.loads(data.stdout)
        for key in ('code', 'summary', 'suggestion'):
            self.assertIn(entry[key], text.stdout)
        # Away from the toolchain root, text mode names a page that opens from here.
        self.assertEqual(text.stdout.splitlines()[-1], f"See {ROOT / entry['reference']}")
        self.assertTrue((ROOT / entry['reference']).is_file())
        local = subprocess.run([sys.executable, ROOT / 'crank', '--explain', 'E160'], cwd=ROOT,
                               text=True, capture_output=True, timeout=60)
        self.assertEqual(local.stdout.splitlines()[-1], 'See ' + entry['reference'])
        self.assertIn('move', text.stdout)

    def test_registry_and_guides(self):
        meanings = explanations.registry((ROOT / explanations.REGISTRY).read_text(encoding='utf-8'))
        self.assertGreater(len(meanings), 150)
        for code in explanations.GUIDANCE:
            with self.subTest(code=code):
                entry = explanations.lookup(code)
                self.assertTrue(entry['ok'], entry)
                self.assertTrue(entry['summary'])
                self.assertTrue(entry['suggestion'])
                self.assertTrue((ROOT / entry['reference']).is_file())
        for code, term in [('E228', 'indirect'), ('E389', 'C ABI'), ('E390', 'collection'),
                           ('E304', 'effects'), ('E209', 'Wasm'), ('R004', 'index'),
                           ('P001', 'hosted'), ('W001', 'Direct Wasm'), ('R033', 'Misaligned')]:
            with self.subTest(code=code):
                entry = explanations.lookup(code)
                self.assertIn(term, entry['summary'] + (entry['suggestion'] or ''))
        self.assertIsNone(explanations.lookup('E191')['suggestion'])

    def test_missing_registry_names_the_absolute_path(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(explanations, 'ROOT', Path(folder)):
            entry = explanations.lookup('W001')
            self.assertFalse(entry['ok'])
            self.assertIn(str(Path(folder) / explanations.REGISTRY), entry['error'])
            # Codes with a built-in summary need no registry.
            self.assertTrue(explanations.lookup('E160')['ok'])

    def test_references_cover_every_answer(self):
        pages = explanations.references()
        self.assertEqual(pages, sorted(set(pages)))
        self.assertIn(explanations.REGISTRY, pages)
        for code in explanations.GUIDANCE:
            self.assertIn(explanations.lookup(code)['reference'], pages)

    def test_unknown_reserved_and_malformed(self):
        for code in ('E250', 'E270', 'E308', 'E394', 'E769', 'E806', 'E999', 'X160', 'E1600', '../E160'):
            with self.subTest(code=code):
                self.assertFalse(explanations.lookup(code)['ok'])
        result = cli('--explain', 'E999')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        self.assertIn('E999', result.stderr)
        result = cli('--explain', 'E12', '--json')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, '')
        entry = json.loads(result.stdout)
        self.assertFalse(entry['ok'])
        self.assertIn('E160', entry['error'])

    def test_explain_checks_only_opts_in_on_the_alias(self):
        path = ROOT / 'tests/reject/views-split-mut-local-whole.crk'
        for command, options in (('bounds', {}), ('--explain-checks', {'explain': True})):
            with self.subTest(command=command), patch.object(sys, 'argv', ['crank', command, str(path), '--json']), \
                    patch('crank_lang.tooling.bounds_report.bounds_report', return_value=0) as report:
                self.assertEqual(crank.main(), 0)
                report.assert_called_once_with(str(path), as_json=True, **options)

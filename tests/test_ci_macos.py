"""Contracts for the two combined macOS jobs, independent of runner OS."""
from collections import Counter
from pathlib import Path
import re
import unittest

from scripts import ci_platform_corpus as corpus

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / '.github/workflows/platforms-macos.yml').read_text(encoding='utf-8')


class MacOSWorkflowTests(unittest.TestCase):
    def test_only_scheduled_and_manual(self):
        triggers = WORKFLOW.split('\non:\n', 1)[1].split('\npermissions:', 1)[0]
        self.assertEqual(re.findall(r'^  (\w+):', triggers, re.M), ['schedule', 'workflow_dispatch'])
        self.assertIn("cron: '17 2 * * *'", triggers)

    def test_both_jobs_run_matching_unit_and_corpus_shards(self):
        matrix = WORKFLOW.split('      matrix:\n', 1)[1].split('    runs-on:', 1)[0]
        self.assertEqual(matrix.strip(), 'shard: [0, 1]')
        self.assertNotIn('matrix.part', WORKFLOW)
        # Two jobs asked for at once: GitHub cancelled one of them for want of a runner.
        self.assertIn('      max-parallel: 1\n', WORKFLOW)
        self.assertIn('PLATFORM_UNIT_SHARD: ${{ matrix.shard }}/2', WORKFLOW)
        self.assertIn('python scripts/ci_platform_corpus.py --shard-index ${{ matrix.shard }} --shard-count 2',
                      WORKFLOW)
        whole = corpus.files_with_tests(0, 1)
        halves = [corpus.files_with_tests(i, 2) for i in range(2)]
        self.assertTrue(all(halves))
        self.assertEqual(Counter(whole), Counter(halves[0] + halves[1]))

    def test_directory_adapter_is_loaded_before_enabling_tests(self):
        compile_at = WORKFLOW.index('runtime/js/wasm-node-dir.c')
        load_at = WORKFLOW.index("node -e 'require(process.argv[1])'")
        enable_at = WORKFLOW.index('echo "CRANK_NODE_DIR_ADDON=$ADDON" >> "$GITHUB_ENV"')
        self.assertLess(WORKFLOW.index('actions/setup-node@'), compile_at)
        self.assertLess(compile_at, load_at)
        self.assertLess(load_at, enable_at)
        self.assertLess(enable_at, WORKFLOW.index('python -m pytest'))

    def test_unit_failure_still_allows_corpus_and_upload(self):
        self.assertIn('fail-fast: false', WORKFLOW)
        self.assertIn('timeout-minutes: 60', WORKFLOW)
        self.assertIn("UNI_UNIT_TEST_TIMEOUT_SECONDS: '1800'", WORKFLOW)
        self.assertIn('--junitxml=outputs/platform/junit.xml tests', WORKFLOW)
        self.assertIn("if: ${{ !cancelled() && steps.tools.outcome == 'success' }}", WORKFLOW)
        self.assertIn('| tee outputs/platform/corpus.log', WORKFLOW)
        self.assertIn('shell: bash', WORKFLOW)
        self.assertIn('if: always()\n        uses: actions/upload-artifact@', WORKFLOW)
        self.assertIn('name: platform-macos-${{ matrix.shard }}-${{ github.run_id }}-${{ github.run_attempt }}',
                      WORKFLOW)
        self.assertIn('path: outputs/platform/', WORKFLOW)
        self.assertIn('retention-days: 14', WORKFLOW)

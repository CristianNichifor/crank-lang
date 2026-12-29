"""Both hosts run the private read probes in the existing no-skip suite."""
import ast
from pathlib import Path
import textwrap
import unittest

from tests import test_cancel_file_read


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = '.github/workflows/server-contract.yml'
TEXT = (ROOT / WORKFLOW).read_text(encoding='utf-8')


class PosixCancellationWorkflowTests(unittest.TestCase):
    def test_changes_to_the_probes_and_their_dependencies_trigger_the_job(self):
        paths = TEXT.split('    paths:\n', 1)[1].split('\npermissions:', 1)[0].splitlines()
        for name in (WORKFLOW, 'tests/test_ci_posix_cancellation.py', 'tests/test_cancel_file_read.py',
                     'tests/support/cancel-file-pair.c', 'benchmarks/paired-file-read/cancel.h',
                     'runtime/c/c_runtime.h', 'runtime/c/c_cancel_file_read.h', 'runtime/c/c_task_file_identity.h'):
            self.assertTrue((ROOT / name).is_file(), name)
            self.assertIn('      - ' + name, paths)

    def test_both_shared_probes_are_unconditional_and_skips_fail(self):
        self.assertIn('["ubuntu-24.04","macos-latest"]', TEXT)
        step = TEXT.split('        id: contract\n', 1)[1].split('\n      - name:', 1)[0]
        source = textwrap.dedent(step.split('        run: |\n', 1)[1])
        tree = ast.parse(source)
        # Inspect only top-level statements. A probe under a platform
        # condition would leave one of the two hosts untested.
        statements = [ast.unparse(node) for node in tree.body]
        run = statements.index('result = unittest.TextTestRunner(verbosity=2).run(suite)')
        for name in ('test_pipe_read_cancellation_and_wake_lifetime', 'test_guarded_cancel_pair'):
            self.assertTrue(callable(getattr(test_cancel_file_read.CancelFileReadTests, name)))
            self.assertIn(f"suite.addTest(CancelFileReadTests('{name}'))", statements[:run])
        self.assertIn('not result.wasSuccessful() or bool(result.skipped)', source)

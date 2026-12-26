"""The tests that need a tool only one CI job has run in that job, and cannot be skipped there."""
import ast
import contextlib
import io
from pathlib import Path
import re
import sys
import types
import unittest
from unittest import mock

from scripts import ci_tool_tests

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / '.github/workflows/correctness.yml').read_text(encoding='utf-8')


def asking_for(tool):
    """Tests with a decorator that looks for the tool on PATH."""
    for path in sorted((ROOT / 'tests').glob('test_*.py')):
        text = path.read_text(encoding='utf-8')
        if not re.search(rf'which\(["\']{tool}["\']\)', text): continue
        for group in ast.parse(text).body:
            for test in group.body if isinstance(group, ast.ClassDef) else ():
                if isinstance(test, ast.FunctionDef) and test.name.startswith('test') and any(
                        f"which('{tool}')" in ast.unparse(decorator)
                        for decorator in group.decorator_list + test.decorator_list):
                    yield f'{path.stem}.{group.name}.{test.name}'


class ToolTests(unittest.TestCase):
    def test_every_test_that_asks_for_gdb_or_valgrind_is_listed(self):
        for tool in ('gdb', 'valgrind'):
            with self.subTest(tool):
                asking = set(asking_for(tool))
                self.assertTrue(asking)
                self.assertLessEqual(asking, set(ci_tool_tests.TESTS))

    def test_native_library_cases_are_required_in_the_tool_job(self):
        from test_crypto import RunTests
        from test_tls import ClientTests
        from test_sqlite_store import SqliteStoreTests
        from test_doc_site_index import DocSiteIndexTests
        for group in (RunTests, ClientTests, SqliteStoreTests, DocSiteIndexTests):
            with self.subTest(group=group.__name__):
                names = {f'{group.__module__}.{group.__name__}.{name}'
                         for name in unittest.defaultTestLoader.getTestCaseNames(group)}
                self.assertTrue(names)
                self.assertLessEqual(names, set(ci_tool_tests.TESTS))

    def test_one_job_installs_the_tools_and_then_runs_the_tests(self):
        job = re.search(r'(?ms)^  kernel-reproducible:\n(.*?)(?=^  \S)', WORKFLOW).group(1)
        steps = [job.index(step) for step in ('run: bash scripts/ci_bootstrap.sh\n', ' -y gdb valgrind libssl-dev libsqlite3-dev\n',
                                              'run: python scripts/ci_tool_tests.py\n')]
        self.assertEqual(steps, sorted(steps))
        # Their versions belong to the key that lets the job reuse an earlier run.
        self.assertIn('      arch: x64\n      extra-packages: llvm-22 gdb valgrind libssl-dev libsqlite3-dev\n', WORKFLOW)

    def test_a_skipped_or_failing_test_fails_the_job(self):
        class Sample(unittest.TestCase):
            def test_good(self): pass
            def test_bad(self): self.fail()
            @unittest.skip('no gdb')
            def test_skipped(self): pass
            def test_skips_itself(self): self.skipTest('no ptrace')

        module = types.ModuleType('tool_test_sample')
        module.Sample = Sample
        with mock.patch.dict(sys.modules, tool_test_sample=module), contextlib.redirect_stderr(io.StringIO()) as shown:
            for names, passed in ((['good'], True), (['good', 'bad'], False), (['good', 'skipped'], False),
                                  (['skips_itself'], False)):
                with self.subTest(names):
                    self.assertEqual(ci_tool_tests.run([f'tool_test_sample.Sample.test_{name}' for name in names]), passed)
        self.assertIn('must run here, but was skipped: no gdb', shown.getvalue())


if __name__ == '__main__':
    unittest.main()

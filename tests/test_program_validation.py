"""No compiler or benchmark launches. Exercise failures on independent cells."""
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import benchmark_programs as bench


class ValidationDiagnosticsTests(unittest.TestCase):
    def test_compiler_diagnostics_include_both_streams_with_bounded_output(self):
        failed = SimpleNamespace(returncode=1, stdout=b'syntax error' + b'x' * 10000, stderr=b'bad module')
        with patch.object(bench.subprocess, 'run', return_value=failed):
            with self.assertRaises(RuntimeError) as error:
                bench.command(['blood', 'build'])
        self.assertIn('syntax error', str(error.exception))
        self.assertIn('bad module', str(error.exception))
        self.assertLess(len(str(error.exception)), 3000)

    def test_failed_build_and_case_leave_other_workloads_visible_but_block_timing(self):
        workloads = ('json', 'sort')
        cases = [bench.Case(name, b'', b'ok') for name in ('small', 'medium')]
        commands = {'blood': ['blood'], 'goose': ['goose']}

        def build(name, base, key, args, env):
            if (name, key) == ('json', 'blood'):
                raise RuntimeError('syntax error')

        def execute(dest, key, case, tools):
            if dest.name == 'json' and key == 'blood':
                self.fail('ran a stale executable after compilation failed')
            if case.name == 'small' and key == 'goose':
                raise ValueError('wrong output')
            return {'status': 0, 'stdout': 'ok'}, {}

        with (tempfile.TemporaryDirectory() as out,
              patch.object(bench.shutil, 'which', side_effect=str),
              patch('scripts.compile_bytecode.compile_bytecode'),
              patch.dict(bench.GENERATORS, dict.fromkeys(workloads, lambda: cases)),
              patch.object(bench, 'file_hashes', return_value={}),
              patch.object(bench, 'system_info', return_value={}),
              patch.object(bench, 'build_commands', return_value=commands),
              patch.object(bench, 'compile_program', side_effect=build),
              patch.object(bench, 'artifact_inventory', side_effect=lambda _, keys: dict.fromkeys(keys, {})),
              patch.object(bench, 'execute', side_effect=execute),
              patch.object(bench, 'runtimes') as timings,
              patch.object(bench.sys, 'stderr', new_callable=io.StringIO) as errors):
            with self.assertRaisesRegex(RuntimeError, '3 validation failures'):
                bench.run('validate', Path(out), 5, workloads)
            report = json.loads((Path(out) / 'validation.json').read_text())
            self.assertFalse(report['complete'])
            self.assertEqual(report['failures'], ['json/blood/build: syntax error',
                                                  'json/goose/small: wrong output',
                                                  'sort/goose/small: wrong output'])
            for message in report['failures']:
                self.assertIn(message, errors.getvalue())
            self.assertEqual(set(report['workloads']['sort']['checks']['medium']), set(commands))
            with self.assertRaisesRegex(ValueError, 'rerun validate'):
                bench.run('measure', Path(out), 5, workloads)
            timings.assert_not_called()

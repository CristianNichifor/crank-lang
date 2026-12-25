"""The config checker agrees with its oracle on every backend."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.program_runs import Interpreted, wasm_runs
from tools.bench import benchmark_programs as bench

TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
ENGINES = ('unified-debug', 'unified-release', 'clang-wasm', 'direct-wasm')
APPLICATION = bench.ROOT / 'applications' / 'config_check'
# The interpreter is slow: a few cases, each of the kinds of answer.
INTERPRETED = ('empty', 'good', 'trailing', 'depth-over', 'escapes', 'bad-utf8-string', 'columns', 'duplicates',
               'wrong-types', 'tags', 'truncated-pair', 'random-0', 'random-1', 'random-2')


def crank(*args, data=b''):
    return subprocess.run([sys.executable, bench.ROOT / 'crank', *args], input=data, capture_output=True, timeout=300)


class ConfigInterpreterCliTests(unittest.TestCase):
    def test_arguments_and_config_errors_have_distinct_statuses(self):
        for flag, status in (('--help', 0), ('--bad', 2), ('--json', 1)):
            with self.subTest(flag=flag):
                proc = crank('run', APPLICATION / 'main.crk', '--', flag, data=b'?')
                self.assertEqual(proc.returncode, status, proc.stderr)
                if flag == '--help':
                    self.assertTrue(proc.stdout.startswith(b'usage: config_check'))
                elif flag == '--bad':
                    self.assertEqual(proc.stdout, b'')
                    self.assertIn(b'usage: config_check', proc.stderr)
                else:
                    self.assertEqual(json.loads(proc.stdout), {
                        'level': 'error', 'message': 'unexpected character',
                        'fields': {'line': '1', 'column': '1'}})


class ConfigPermissionsTests(unittest.TestCase):
    def test_named_file_requires_explicit_path_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('main.crk', 'syntax.crk'):
                shutil.copyfile(APPLICATION / name, root / name)
            (root / 'crank.toml').write_text('[permissions]\nproject = ["files", "input", "output", "args"]\n')
            proc = crank('check', root / 'main.crk')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b'E410', proc.stderr)
            self.assertIn(b'anywhere', proc.stderr)


@unittest.skipUnless(TOOLS['clang'] and TOOLS['node'], 'clang and node required')
class ConfigCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        commands = bench.build_commands('config-check', cls.folder, TOOLS)
        for key in ENGINES:
            (cls.folder / key).mkdir()
            bench.command(commands[key], timeout=300)
        cls.cases = {case.name: case for case in bench.config_check() if case.name != 'large'}

    def test_every_backend_matches_the_oracle(self):
        cases = list(self.cases.values())
        runs = {key: wasm_runs(bench.artifact(self.folder, key), [case.data for case in cases], TOOLS['node'])
                for key in ENGINES if key in bench.WASM}
        for at, case in enumerate(cases):
            for key in ENGINES:
                with self.subTest(case=case.name, engine=key):
                    if key in runs:
                        status, output, whole = runs[key][at]
                        bench.check_outcome(case, status, output, key)
                        self.assertTrue(whole, 'input not fully read')
                    else: bench.execute(self.folder, key, case, TOOLS)

    def test_interpreter_matches_the_oracle(self):
        interpreted = Interpreted(bench.source_path('config-check'), 20_000_000)
        for name in INTERPRETED:
            case = self.cases[name]
            with self.subTest(case=name):
                status, output, _ = interpreted.run(given=case.data)
                bench.check_outcome(case, status, output, 'interpreter')
        run = crank('run', bench.source_path('config-check'), '--steps', '20000000', data=case.data)
        bench.check_outcome(case, run.returncode, run.stdout, 'crank run')

    def test_native_reads_the_named_file(self):
        good, bad = self.cases['good'], self.cases['wrong-types']
        good_file, bad_file = self.folder / 'good.json', self.folder / 'bad.json'
        good_file.write_bytes(good.data)
        bad_file.write_bytes(bad.data)
        for key in ('unified-debug', 'unified-release'):
            program = bench.artifact(self.folder, key)
            for args, status, out, err in (
                    ([good_file], 0, b'', b''),
                    ([bad_file], 1, bad.stdout, b''),
                    ([self.folder / 'missing'], 2, b'', b'no such file or directory'),
                    ([self.folder], 2, b'', b'directory'),
                    ([good_file, good_file], 2, b'', b'usage: config_check [file]')):
                with self.subTest(engine=key, args=args):
                    run = subprocess.run([program, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout), (status, out))
                    self.assertIn(err, run.stderr.lower())

    def test_cli_validates_arguments_before_reading_input(self):
        good = self.cases['good'].data
        (self.folder / '--help').write_bytes(good)
        for key in ('unified-debug', 'unified-release'):
            program = bench.artifact(self.folder, key)
            def run(*args, data=b'bad JSON'):
                return subprocess.run([program, *args], input=data, cwd=self.folder,
                                      capture_output=True, timeout=60)
            for flag in ('-h', '--help'):
                with self.subTest(engine=key, flag=flag):
                    proc = run(flag)
                    self.assertEqual((proc.returncode, proc.stderr), (0, b''))
                    self.assertIn(b'usage: config_check', proc.stdout)
                    self.assertIn(b'Exit 0', proc.stdout)
            for args in [('',), ('--',), ('--bad',), ('--help', 'extra'), ('--', '', 'second')]:
                with self.subTest(engine=key, args=args):
                    proc = run(*args, data=good)
                    self.assertEqual((proc.returncode, proc.stdout), (2, b''))
                    self.assertIn(b'usage: config_check', proc.stderr)
            for proc in (run('--', '--help'), run('-', data=good)):
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b'', b''))

    def test_json_diagnostics_are_bounded_and_keep_exit_status(self):
        literal = self.folder / '--json'
        literal.write_bytes(b'\n  ?')
        many = b'{' + b','.join(b'"unknown%d":0' % i for i in range(120)) + b'}'
        for key in ('unified-debug', 'unified-release'):
            program = bench.artifact(self.folder, key)

            def run(*args, data=b''):
                return subprocess.run([program, '--json', *args], input=data, cwd=self.folder,
                                      capture_output=True, timeout=60)

            with self.subTest(engine=key):
                good = run('-', data=self.cases['good'].data)
                self.assertEqual((good.returncode, good.stdout, good.stderr), (0, b'', b''))
                bad = run('--', '--json')
                self.assertEqual((bad.returncode, bad.stderr), (1, b''))
                self.assertEqual(bad.stdout, b'{"level":"error","message":"unexpected character",'
                                             b'"fields":{"line":"2","column":"3"}}\n')
                for args in [('--json',), ('--help',), ('a', 'b'), ('--',), ('missing.json',)]:
                    invalid = run(*args)
                    self.assertEqual((invalid.returncode, invalid.stdout), (2, b''))
                    self.assertTrue(invalid.stderr.startswith(b'config_check: '))
                for name in ('escapes', 'bad-utf8-string', 'duplicates', 'wrong-types', 'columns'):
                    case = self.cases[name]
                    result = run(data=case.data)
                    self.assertEqual((result.returncode, result.stderr), (case.status, b''))
                    expected = []
                    for row in case.stdout.decode().splitlines():
                        line, column, message = row.split(':', 2)
                        expected.append(dict(level='error', message=message.lstrip(),
                                             fields=dict(line=line, column=column)))
                    self.assertEqual([json.loads(r) for r in result.stdout.splitlines()], expected)
                capped = run(data=many)
                self.assertEqual((capped.returncode, capped.stderr), (1, b''))
                records = capped.stdout.splitlines(keepends=True)
                self.assertEqual(len(records), 101)
                self.assertTrue(all(len(r) <= 2048 for r in records))
                self.assertEqual(json.loads(records[-1])['message'], 'too many problems, giving up')

    @unittest.skipUnless(Path('/dev/full').exists(), 'requires a failing output device')
    def test_json_write_failure_takes_precedence_over_invalid_config(self):
        for key in ('unified-debug', 'unified-release'):
            with self.subTest(engine=key), open('/dev/full', 'wb') as full:
                run = subprocess.run([bench.artifact(self.folder, key), '--json'], input=b'?',
                                     stdout=full, stderr=subprocess.PIPE, timeout=60)
                self.assertEqual(run.returncode, 2)
                self.assertIn(b'output write failed', run.stderr)

    def test_unit_tests_pass_on_every_backend(self):
        run = crank('test', '--backend', 'all', APPLICATION / 'main.crk')
        self.assertEqual(run.returncode, 0, run.stdout.decode() + run.stderr.decode())
        self.assertEqual(run.stdout.count(b'tests passed'), 4)


if __name__ == '__main__':
    unittest.main()

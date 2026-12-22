"""The config checker agrees with its oracle on every backend."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.bench import benchmark_programs as bench

TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
ENGINES = ('unified-debug', 'unified-release', 'clang-wasm', 'direct-wasm')
APPLICATION = bench.ROOT / 'applications' / 'config_check'
# The interpreter is slow: a few cases, each of the kinds of answer.
INTERPRETED = ('empty', 'good', 'trailing', 'depth-over', 'escapes', 'bad-utf8-string', 'columns', 'duplicates',
               'wrong-types', 'tags', 'truncated-pair', 'random-0', 'random-1', 'random-2')


def crank(*args, data=b''):
    return subprocess.run([sys.executable, bench.ROOT / 'crank', *args], input=data, capture_output=True, timeout=300)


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
        for name, case in self.cases.items():
            for key in ENGINES:
                with self.subTest(case=name, engine=key):
                    bench.execute(self.folder, key, case, TOOLS)

    def test_interpreter_matches_the_oracle(self):
        for name in INTERPRETED:
            case = self.cases[name]
            with self.subTest(case=name):
                run = crank('run', bench.source_path('config-check'), '--steps', '20000000', data=case.data)
                bench.check_outcome(case, run.returncode, run.stdout, 'interpreter')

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

    def test_unit_tests_pass_on_every_backend(self):
        run = crank('test', '--backend', 'all', APPLICATION / 'main.crk')
        self.assertEqual(run.returncode, 0, run.stdout.decode() + run.stderr.decode())
        self.assertEqual(run.stdout.count(b'tests passed'), 4)


if __name__ == '__main__':
    unittest.main()

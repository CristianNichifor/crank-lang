"""The log summary agrees with its oracle and its C port on every backend."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.bench import benchmark_programs as bench

TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
ENGINES = ('unified-debug', 'unified-release', 'clang-wasm', 'direct-wasm', 'c')
APPLICATION = bench.ROOT / 'applications' / 'log_summary'


def crank(*args, data=b''):
    return subprocess.run([sys.executable, bench.ROOT / 'crank', *args], input=data, capture_output=True, timeout=300)


@unittest.skipUnless(TOOLS['clang'] and TOOLS['node'], 'clang and node required')
class LogSummaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        commands = bench.build_commands('log-summary', cls.folder, TOOLS)
        for key in ENGINES:
            (cls.folder / key).mkdir()
            bench.command(commands[key], timeout=300)
        cls.cases = {case.name: case for case in bench.log_summary() if case.name != 'large'}

    def test_every_backend_matches_the_oracle(self):
        for name, case in self.cases.items():
            for key in ENGINES:
                with self.subTest(case=name, engine=key):
                    bench.execute(self.folder, key, case, TOOLS)

    def test_interpreter_matches_the_oracle(self):
        for name, case in self.cases.items():
            if len(case.data) > 2048:
                continue
            with self.subTest(case=name):
                run = crank('run', bench.source_path('log-summary'), '--steps', '2000000', data=case.data)
                bench.check_outcome(case, run.returncode, run.stdout, 'interpreter')

    def test_native_reads_the_named_file(self):
        case = self.cases['medium']
        log = self.folder / 'app.log'
        log.write_bytes(case.data)
        for key in ('unified-debug', 'unified-release', 'c'):
            program = bench.artifact(self.folder, key)
            for args, status, out, err in (
                    ([log], 0, case.stdout, b''),
                    ([self.folder / 'missing'], 1, b'', b'no such file or directory'),
                    ([self.folder], 1, b'', b'directory'),
                    ([log, log], 1, b'', b'usage: log_summary [file]')):
                if key == 'c' and args == [self.folder]:
                    continue  # fopen accepts a directory; the read fails later
                with self.subTest(engine=key, args=args):
                    run = subprocess.run([program, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout), (status, out))
                    self.assertIn(err, run.stderr.lower())

    def test_unit_tests_pass_on_every_backend(self):
        for name, count in (('main.crk', 3), ('checks.crk', 7)):
            with self.subTest(file=name):
                run = crank('test', '--backend', 'all', APPLICATION / name)
                self.assertEqual(run.returncode, 0, run.stdout.decode() + run.stderr.decode())
                self.assertEqual(run.stdout.count(f'{count}/{count} tests passed'.encode()), 4, run.stdout)


if __name__ == '__main__':
    unittest.main()

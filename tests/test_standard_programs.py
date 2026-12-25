"""Every standard workload agrees with its oracle on small inputs across engines and ports."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.native_build import COFF, ELF
from tests.program_runs import Interpreted, wasm_runs
from tools.bench import benchmark_programs as bench

TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
QUICK = ('medium', 'large')


class ProgramPaths(unittest.TestCase):
    def test_build_and_execution_use_the_same_platform_artifacts(self):
        dest = Path('scratch directory')
        tools = {name: name for name in TOOLS}
        for target, filename in ((COFF, 'program.exe'), (ELF, 'program')):
            with self.subTest(target=target.format), patch.object(bench, 'host_target', return_value=target):
                commands = bench.build_commands('json', dest, tools)
                for key in commands:
                    expected = dest / key / ('module.wasm' if key in bench.WASM else filename)
                    self.assertEqual(bench.artifact(dest, key), expected)
                    if key in ('c', 'go', 'rust'):
                        self.assertEqual(commands[key][commands[key].index('-o') + 1], str(expected))
                    if key == 'zig':
                        self.assertIn('-femit-bin=' + str(expected), commands[key])
                self.assertEqual('-lm' in commands['c'], target == ELF)
                self.assertEqual('-fuse-ld=lld' in commands['c'], target == COFF)


@unittest.skipUnless(TOOLS['clang'] and TOOLS['node'], 'clang and node required')
class StandardProgramTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.env = {**os.environ, 'GOCACHE': str(cls.folder / 'go-cache'), 'GOTOOLCHAIN': 'local',
                   'GOFLAGS': '', 'GOWORK': 'off', 'ZIG_GLOBAL_CACHE_DIR': str(cls.folder / 'zig'),
                   'ZIG_LOCAL_CACHE_DIR': str(cls.folder / 'zig-local')}

    def check_workload(self, workload):
        dest = self.folder / workload
        commands = bench.build_commands(workload, dest, TOOLS)
        commands.pop('unified-debug')
        # Keep the byte oracle and Crank engines running on hosts that
        # lack one of the separate reference toolchains.
        for key, tool in (('rust', 'rustc'), ('go', 'go')):
            if not TOOLS[tool]:
                commands.pop(key)
        if 'zig' in commands and workload != 'nbody':
            # Zig's optimizer takes half a minute for each port. One port is built as
            # the benchmarks build it; Debug has the same safety checks as ReleaseSafe.
            commands['zig'][commands['zig'].index('ReleaseSafe')] = 'Debug'
        for key, args in commands.items():
            (dest / key).mkdir(parents=True, exist_ok=True)
            bench.command(args, env=self.env, timeout=300)
        cases = [c for c in bench.GENERATORS[workload]() if c.name not in QUICK]
        runs = {key: wasm_runs(bench.artifact(dest, key), [case.data for case in cases], TOOLS['node'])
                for key in commands if key in bench.WASM}
        source = bench.source_path(workload)
        interpreted, commanded = Interpreted(source, 200_000), False
        for at, case in enumerate(cases):
            for key in commands:
                with self.subTest(case=case.name, engine=key):
                    if key in runs:
                        status, output, whole = runs[key][at]
                        bench.check_outcome(case, status, output, key)
                        self.assertTrue(whole, 'input not fully read')
                    else: bench.execute(dest, key, case, TOOLS)
            if bench.interpreted(workload, case):
                with self.subTest(case=case.name, engine='interpreter'):
                    status, output, _ = interpreted.run(given=case.data)
                    bench.check_outcome(case, status, output, 'interpreter')
                    if not commanded:  # one case through the command itself
                        run = subprocess.run([sys.executable, bench.ROOT / 'crank', 'run', source, '--steps', '200000'],
                                             input=case.data, capture_output=True, timeout=120)
                        bench.check_outcome(case, run.returncode, run.stdout, 'crank run')
                        commanded = True

    def test_nbody(self):
        self.check_workload('nbody')

    def test_binary_trees(self):
        self.check_workload('binary-trees')

    def test_word_count(self):
        self.check_workload('word-count')

    def test_json(self):
        self.check_workload('json')

    def test_sort(self):
        self.check_workload('sort')

    def test_group_by(self):
        self.check_workload('group-by')


if __name__ == '__main__':
    unittest.main()

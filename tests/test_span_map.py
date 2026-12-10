"""core.span_map prototype (docs/BORROWED-KEY-MAP.md): the span-keyed word count
matches the word-count oracle, and the API fixture agrees, on every engine."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import benchmark_programs as bench

ROOT = bench.ROOT
TOOLS = {k: shutil.which(k) for k in ('clang', 'node')}
PROGRAMS = {'spans': ROOT / 'benchmarks/programs/word-count/spans.uni',
            'api': ROOT / 'tests/pass/span-map.uni'}
ENGINES = {'unified-release': ['--target', 'native', '--release'],
           'clang-wasm': ['--target', 'wasm', '--release'],
           'direct-wasm': ['--target', 'wasm', '--wasm-backend', 'direct']}


@unittest.skipUnless(all(TOOLS.values()), 'clang and node required')
class SpanMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        for name, source in PROGRAMS.items():
            for key, flags in ENGINES.items():
                bench.command([sys.executable, str(ROOT / 'uni.py'), 'build', str(source), *flags,
                               '-o', str(cls.folder / name / key)], timeout=300)

    def check(self, name, cases):
        for case in cases:
            for key in ENGINES:
                with self.subTest(case=case.name, engine=key):
                    bench.execute(self.folder / name, key, case, TOOLS)
            if len(case.data) <= 2048:
                run = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', PROGRAMS[name], '--steps', '400000'],
                                     input=case.data, capture_output=True, timeout=120)
                with self.subTest(case=case.name, engine='interpreter'):
                    bench.check_outcome(case, run.returncode, run.stdout, 'interpreter')

    def test_word_count_oracle(self):
        self.check('spans', [c for c in bench.GENERATORS['word-count']() if c.name not in ('medium', 'large')])

    def test_api_fixture(self):
        self.check('api', [bench.Case('api', b'', b'span map ok\n')])


if __name__ == '__main__':
    unittest.main()

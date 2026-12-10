import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TWINS = ROOT / 'benchmarks' / 'programs' / 'typed-errors'
WORK = tempfile.TemporaryDirectory()


def build(source, *flags):
    """Build one twin at a fixed path, so artifacts differ only by content."""
    work = Path(WORK.name)
    shutil.rmtree(work / 'out', ignore_errors=True)
    program = work / 'p' / 'main.uni'
    program.parent.mkdir(exist_ok=True)
    shutil.copy(source, program)
    subprocess.run([sys.executable, ROOT / 'uni.py', 'build', 'p/main.uni', *flags, '-o', 'out'],
                   cwd=work, check=True, capture_output=True)
    return {path.name: path.read_bytes() for path in (work / 'out').iterdir()
            if path.suffix in {'.wasm', '.c'}}


class TypedErrorTwins(unittest.TestCase):
    """E!T must cost no more than the !T twin: today both lower to one program."""

    def test_direct_wasm_is_byte_identical_to_the_string_twin(self):
        flags = ('--target', 'wasm', '--wasm-backend', 'direct')
        self.assertEqual(build(TWINS / 'main.uni', *flags), build(TWINS / 'string.uni', *flags))

    @unittest.skipUnless(shutil.which('clang'), 'clang required')
    def test_emitted_c_and_clang_wasm_are_byte_identical_to_the_string_twin(self):
        flags = ('--target', 'wasm', '--release')
        typed = build(TWINS / 'main.uni', *flags)
        self.assertIn('module.wasm', typed)
        self.assertEqual(typed, build(TWINS / 'string.uni', *flags))

    def test_interpreter_agrees_on_the_fixture(self):
        run = subprocess.run([sys.executable, ROOT / 'uni.py', 'run', ROOT / 'tests' / 'pass' / 'typed-errors.uni'],
                             capture_output=True, check=True)
        self.assertEqual(run.stdout, b'42\n-1\n-3\n0\n')


if __name__ == '__main__':
    unittest.main()

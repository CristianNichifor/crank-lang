"""Backends drop sqrt's domain check only where the operand is never negative."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402
SOURCE = """error Error { Failed }

fn main() -> Error!i32 {
    let x = -1.0
    let square = x * x
    let total = square + x * x
    print(sqrt(total))
    print(sqrt(x))
    return 0
}
"""


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class SqrtDomainCheckTests(unittest.TestCase):
    def test_only_the_unproven_operand_keeps_its_trap(self):
        with TemporaryDirectory() as scratch:
            source = Path(scratch) / 'main.crk'
            source.write_text(SOURCE)
            out = Path(scratch) / 'out'
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', '--target', 'native',
                            '--native-artifact', 'exe', '-o', str(out), str(source)],
                           check=True, capture_output=True)
            emitted = (out / 'module.c').read_text()
            self.assertEqual(emitted.count('__builtin_sqrt('), 2)
            self.assertEqual(emitted.count('< 0) uni_trap_at("R008"'), 1)
            run = subprocess.run([str(out / host_target().program_name)], capture_output=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertTrue(run.stdout.startswith(b'1.4142135623730951'), run.stdout)


if __name__ == '__main__':
    unittest.main()

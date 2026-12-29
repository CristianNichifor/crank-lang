"""A request leaves its program to reference counting, not to the collection before the next request."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

SESSION = '''
from pathlib import Path
import gc
from unittest import mock
from weakref import ref
root = Path(__file__).parent
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession

path = root / 'main.crk'
source = ('fn scale(n: i32) -> i32 { return n * 2 }\\n'
          'fn pick(comptime T: Type, a: T, b: T) -> T { if true { return a } return b }\\n'
          'fn sum(items: []i32) -> i32 { mut total = 0 for item in items { total += scale(item) } return total }\\n'
          'fn main() { let items = [3]i32{1, 2, 3} print(sum(items[0..3])) print(pick(i32, 1, 2)) }\\n')
held = []
generate = CBackend.generate

def watched(self):
    result = generate(self)
    held.extend(map(ref, (self, *self.ir.functions.values())))
    return result

def cyclic(self):
    result = watched(self)
    self.itself = self
    return result

session = CEmissionSession()
path.write_text(source)
session.emit(path)

def survivors(replacement, text):
    """How many functions and backends of one request outlive it while no collection can run."""
    held.clear()
    path.write_text(text)
    gc.disable()
    try:
        with mock.patch.object(CBackend, 'generate', replacement):
            emission = session.emit(path)
        assert len(held) > 4 and emission.source
        return sum(item() is not None for item in held)
    finally:
        gc.enable()

assert survivors(watched, source.replace('n * 2', 'n * 3')) == 0
# Control: one cycle through the backend keeps the program, and this test sees it.
assert survivors(cyclic, source.replace('n * 2', 'n * 4')) > 4
session.close()
'''


class SessionRequestRelease(unittest.TestCase):
    def test_a_finished_request_keeps_no_program(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Path(folder) / 'client.py'
            client.write_text(SESSION)
            done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'crank_lang/incremental/compiler_bootstrap.py', client],
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == '__main__':
    unittest.main()

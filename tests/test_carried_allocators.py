"""A recheck that carries a body over still gives its allocator calls the operation of their provider."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
PRELUDE = '''
from pathlib import Path
from unittest.mock import patch
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend import frontend
from crank_lang.ir import ir as lowering
from tools.bench.benchmark_semantic_session import compile_fresh_stable, canonical_ir_sha256
path = Path(__file__).parent / 'main.crk'
SOURCE = """import "base:mem"
fn fill(heap: mut Allocator, n: i32) -> mem.Error!Buffer(i32) {
    mut out = try buffer.reserve(i32, mut heap, 1)
    for k in 0..n { try buffer.push(mut out, k) }
    return move out
}
fn total(values: []i32) -> i32 {
    mut sum = 0
    for value in values { sum = sum + value }
    return sum
}
fn edited(n: i32) -> i32 { return n + 1 }
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let values = try fill(mut heap, 4)
    print(total(values), edited(1))
}
"""
path.write_text(SOURCE)
real, seen = lowering.Lowerer.lower, []
import crank_lang.ir.allocator_lowering as allocators
lower_allocators = allocators.lower_allocators
def observe(ir, allocating):
    seen.append(set(allocating))
    return lower_allocators(ir, allocating)
allocators.lower_allocators = observe

def request(session, edit):
    """The names whose allocator calls were lowered, for a bundle equal to a fresh one."""
    path.write_text(SOURCE.replace('n + 1', f'n + {edit}'))
    seen.clear()
    result = session.compile(path)
    names = seen[0]
    fresh = compile_fresh_stable(path)
    assert canonical_ir_sha256(result.ir) == canonical_ir_sha256(fresh)
    assert (result.source, result.manifest) == CBackend(fresh).generate()
    return names, seen[1]
'''


class CarriedAllocatorTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(PRELUDE + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'),
                                     str(script)], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_only_functions_that_name_an_allocator_are_read_again(self):
        self.client('''
            session = CEmissionSession(reuse_unchanged_bundle=False)
            cold, fresh = request(session, 1)
            assert 'fill' in cold and cold == fresh, (cold, fresh)
            for edit in (2, 3, 1):
                warm, fresh = request(session, edit)
                assert 'fill' in warm and 'total' not in warm and 'edited' not in warm, warm
                assert warm == fresh, (warm, fresh)
            session.close()
        ''')

    def test_a_carried_function_that_is_left_out_is_noticed(self):
        # The control: a source checker that names no function leaves the call of a carried body as written.
        self.client('''
            session = CEmissionSession(reuse_unchanged_bundle=False)
            request(session, 1)
            check = frontend.Checker.check_program
            def forgetful(checker):
                if checker.source_allocating is not None: checker.source_allocating = set()
                return check(checker)
            with patch.object(frontend.Checker, 'check_program', forgetful):
                try: request(session, 2)
                except AssertionError: raise SystemExit(0)
                except Exception: raise SystemExit(0)
            raise SystemExit('the missing name changed nothing')
        ''')


if __name__ == '__main__':
    unittest.main()

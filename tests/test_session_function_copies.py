"""A session accepts several functions made out of one declaration, and each keeps its own code."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

SESSION = '''
import sys
from pathlib import Path
from unittest import mock
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend import closures, traits
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

entry = Path(__file__).parent / 'main.crk'
CLOSURES = """fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 { return f(x) + 1 }
fn main() {
    let a: i32 = 10
    print(apply(3, fn (v) { return v + %d }))
    print(apply(4, fn [copy a](v) { return v * a }))
}
"""
FOR_MUT = """import "base:iter"
type Pair { items: [2]i64, len: usize }
type Lone { item: i64 }
impl iter.MutableIterable for Pair {
    fn start(self: ref Pair) -> usize { return 0 }
    fn has_item(self: ref Pair, cursor: usize) -> bool { return cursor < self.len }
    fn item(self: mut Pair, cursor: usize) -> mut i64 { return mut self.items[cursor] }
    fn advance(self: ref Pair, cursor: usize) -> usize { return cursor + 1 }
}
impl iter.MutableIterable for Lone {
    fn start(self: ref Lone) -> usize { return 0 }
    fn has_item(self: ref Lone, cursor: usize) -> bool { return cursor < 1 }
    fn item(self: mut Lone, cursor: usize) -> mut i64 { return mut self.item }
    fn advance(self: ref Lone, cursor: usize) -> usize { return cursor + 1 }
}
fn fill(comptime C: Type, c: mut C, z: C.Item) where C: iter.MutableIterable {
    for mut x in c { x = z }
}
fn main() {
    mut pair = Pair { items: [2]i64 {1, 2}, len: 2 }
    mut lone = Lone { item: 3 }
    fill(Pair, mut pair, %d)
    fill(Lone, mut lone, 5)
    print(pair.items[0] + lone.item)
}
"""
PROGRAMS = {'closures': (CLOSURES, closures), 'for_mut': (FOR_MUT, traits)}

def fresh():
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
    assert not diagnostics, diagnostics
    backend = CBackend(lower(checker))
    source, manifest = backend.generate()
    return source, backend.native_header, dict(backend.native_modules), backend.native_entry

def warm(session):
    item = session.emit(entry)
    return item.source, item.native_header, dict(item.native_modules), item.native_entry

session = CEmissionSession()
template, maker = PROGRAMS[sys.argv[1]]
seen = []
for number in (2, 7, 7, 2):
    entry.write_text(template % number)
    result = warm(session)
    assert result == fresh(), number
    seen.append(result)
assert seen[0] == seen[3] != seen[1] == seen[2]

# Control: copies that keep the declaration's identity are refused, not mixed up.
session.clear()
with mock.patch.object(maker, 'forget_declaration', lambda function: None):
    try: session.emit(entry)
    except RuntimeError as error: assert 'collides' in str(error), error
    else: raise AssertionError('two functions held one identity')
print('done')
'''


class FunctionCopyTests(unittest.TestCase):
    def check(self, program):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "session.py"
            script.write_text(SESSION)
            run = subprocess.run([sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
                                  str(script), program], cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual((run.returncode, run.stdout), (0, "done\n"), run.stderr)

    def test_closure_calls(self): self.check("closures")

    def test_for_mut_calls(self): self.check("for_mut")


if __name__ == "__main__": unittest.main()

"""A ptr.of root is address-taken for index facts: a pointer write can move the index."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm_memory import address_taken_bindings

ROOT = Path(__file__).resolve().parents[1]

SOURCE = """module tests.ptr_of_bounds_facts
import "base:ptr"

fn bump(i: mut usize) { i += 1 }

fn through_pointer(values: []u8, start: usize) -> u8 {
    mut i = start
    if i < values.len {
        unsafe {
            let p = ptr.of_mut(mut i)
            ptr.write(p, 99)
        }
        return values[i]
    }
    return 0
}

fn through_call(values: []u8, start: usize) -> usize {
    mut i = start
    bump(mut i)
    return i + values.len
}

fn main() -> i32 {
    let values = [3]u8 {1, 2, 3}
    print(through_pointer(values, 1))
    return 0
}
"""


class PtrOfBoundsFactsTests(unittest.TestCase):
    def test_ptr_of_root_blocks_index_facts_but_a_plain_lend_does_not(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'ptr_of.crk')
            source.write_text(SOURCE)
            ir = checked(str(source))
        def root(name):
            fn = ir.functions[name]
            return next(b for b in (n.attrs['binding'] for n in walk(fn) if n.kind == 'name' and n.value == 'i'
                                    and 'binding' in n.attrs)), fn
        pointer_root, pointer_fn = root('through_pointer')
        self.assertIn(pointer_root, address_taken_bindings(pointer_fn, ir, persistent=True))
        self.assertIn(pointer_root, address_taken_bindings(pointer_fn, ir))
        call_root, call_fn = root('through_call')
        self.assertNotIn(call_root, address_taken_bindings(call_fn, ir, persistent=True))
        self.assertIn(call_root, address_taken_bindings(call_fn, ir))

    def test_index_after_a_pointer_write_is_still_checked(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'ptr_of.crk')
            source.write_text(SOURCE)
            run = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', 'direct-wasm',
                                  str(source)], capture_output=True, timeout=120, cwd=tmp)
            self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertNotIn(b'99', run.stdout)


def walk(node):
    pending = [node]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(current.children)


if __name__ == '__main__':
    unittest.main()

"""Preserve an outer slice element across a nested iteration and owner replacement."""
import shutil
import tempfile
import unittest

from tools.checks import batches, stale_views


# Reduced from seed 19000093. Keep the allocation order and both early exits:
# the second outer byte was zero in a native release build, ending the loop.
NESTED = batches.Case('''fn NAME() -> Error!void {
    mut m = try mk(1)
    mut r = try mr(21)
    mut l = try ml(51)
    mut en = try me()
    let i0: usize = 0
    let i1: usize = 1
    for outer in names(K { m: ref l[i1] }) {
        let bytes = idg(u8, namesof(l[i0]))
        for inner in datb(B { s: bytes, arr: [4]u8 { 1, 2, 3, 4 }, n: 0 }) {
            m.id += 1
            print(inner)
            if inner == 0 { break }
        }
        m = try mk(9)
        print(outer)
        if outer == 0 { break }
    }
}
''', '51\n51\n51\n61\n' * 3)


class NestedSliceLoops(unittest.TestCase):
    def check_output(self, backend):
        with tempfile.TemporaryDirectory() as work:
            self.assertEqual(batches.fault(stale_views.PRELUDE, NESTED, work, (backend,)),
                             ('safe, accepted', None))

    def test_interpreter(self):
        self.check_output('interpreter')

    @unittest.skipUnless(shutil.which('clang'), 'native release requires Clang')
    def test_native_release(self):
        self.check_output('release')

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import tempfile

from crank_lang.frontend.modules import compile_path


def warnings_of(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "main.crk"
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
    assert not diagnostics, diagnostics
    return [w.code for w in checker.warnings]


class UnusedUnsafeTest(unittest.TestCase):
    def test_unsafe_without_an_unsafe_operation_warns(self):
        self.assertEqual(warnings_of("fn main() {\n    unsafe {\n        print(1)\n    }\n}\n"), ["W370"])

    def test_unsafe_around_a_pointer_read_is_quiet(self):
        source = ('import "base:ptr"\n\nfn main() {\n    let x = 1\n'
                  '    unsafe {\n        print(ptr.read(ptr.of(ref x)))\n    }\n}\n')
        self.assertEqual(warnings_of(source), [])

    def test_unsafe_around_an_arena_from_an_address_is_quiet(self):
        source = ('import "base:mem"\n\nfn left(base: usize) -> mem.ArenaError!usize {\n    unsafe {\n'
                  '        mut space = try arena_from_address(base, 64)\n        return arena_remaining(mut space)\n    }\n}\n\n'
                  'fn main() {\n    print(left(4096) catch 0)\n}\n')
        self.assertEqual(warnings_of(source), [])

    def test_unsafe_around_an_unsafe_atomic_ordering_is_quiet(self):
        # Without the block each of these is E763, so the block is not unused.
        for call in ("print(atomic.load(u32, flag, atomic.MemoryOrder.acquire))",
                     "atomic.store(u32, flag, 7, atomic.MemoryOrder.release)",
                     "print(atomic.wrapping_add(u32, flag, 1, atomic.MemoryOrder.acquire_release))"):
            with self.subTest(call=call):
                source = ('import "base:atomic"\n\nfn main() {\n    let flag = atomic.cell(u32, 0)\n'
                          '    unsafe {\n        ' + call + '\n    }\n}\n')
                self.assertEqual(warnings_of(source), [])

    def test_unsafe_around_a_safe_atomic_ordering_warns(self):
        source = ('import "base:atomic"\n\nfn main() {\n    let flag = atomic.cell(u32, 0)\n'
                  '    unsafe {\n        print(atomic.load(u32, flag, atomic.MemoryOrder.sequentially_consistent))\n    }\n}\n')
        self.assertEqual(warnings_of(source), ["W370"])


if __name__ == "__main__":
    unittest.main()

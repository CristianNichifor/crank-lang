"""Native code generation that avoids copies and unreachable cleanup."""
from pathlib import Path
import re
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from tools.checks.conformance import checked


SOURCE = """import "base:mem"

error Error { include mem.Error }

type Pair {
    left: u64
    right: u64
}

fn left_of(items: []Pair, index: usize) -> u64 {
    let item = items[index]
    return item.left
}

fn copied(items: mut []Pair, index: usize) -> u64 {
    let item = items[index]
    items[index].left = 7
    return item.left
}

fn owned(n: usize) -> Error!usize {
    mut heap = system_allocator()
    let kept = try buffer.fill(mut heap, n, 1 as u8)
    if n > 2 { return kept.len }
    return n
}

fn main() -> Error!i32 {
    mut items = [2]Pair {Pair { left: 1, right: 2 }, Pair { left: 3, right: 4 }}
    let total = left_of(view(items), 1) + copied(mut items, 0)
    let size = try owned(3)
    return (total + size as u64) as i32
}
"""


class NativeCodegenCopyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'codegen.crk'
            path.write_text(SOURCE)
            cls.emitter = CBackend(checked(path))
            cls.source, _ = cls.emitter.generate()

    def function_body(self, name):
        symbol = self.emitter.function_symbols[name]
        match = re.search(rf'^static [^;\n]*?\b{symbol}\([^;\n]*\)\s*\{{(.*?)^\}}',
                          self.source, flags=re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match, name)
        return match[1]

    def test_shared_slice_element_is_read_in_place(self):
        body = self.function_body('left_of')
        self.assertRegex(body, r'const \w+ \*u_item_\d+ = &')

    def test_mutable_slice_element_is_copied(self):
        body = self.function_body('copied')
        self.assertNotRegex(body, r'\*u_item_\d+ = &')

    def test_no_statement_follows_a_final_return(self):
        lines = self.function_body('owned').splitlines()
        self.assertTrue(any('uni_release' in line for line in lines))
        for line_number, line in enumerate(lines[:-1]):
            if re.match(r'\s+return\b', line):
                following = lines[line_number + 1].strip()
                self.assertTrue(following.startswith('}') or following.startswith('#'),
                                f'{line!r} is followed by {following!r}')


if __name__ == '__main__':
    unittest.main()

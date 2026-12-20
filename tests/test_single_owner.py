"""Private allocator-backed one-element owner contract."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from tools.checks import fuzz_differential as fuzz
from tools.checks.conformance import checked


EXAMPLE = Path(__file__).resolve().parents[1] / 'tools/checks/single_owner'


class SingleOwnerTests(unittest.TestCase):
    def test_exactly_once_cleanup(self):
        for release in (False, True):
            with tempfile.TemporaryDirectory() as work:
                results = fuzz.execute_checked(checked(EXAMPLE / 'main.crk'), Path(work), release)
            for backend, result in results.items():
                with self.subTest(backend=backend, release=release):
                    self.assertEqual(result['status'], 'exit:0', result)
                    self.assertEqual(result['output'].decode().splitlines(),
                                     ['drop 1', 'drop 2', 'drop 3', 'drop 4', 'drop 5', 'drop 6'])

    def test_lifetime(self):
        source = '''import "base:mem"
import single.{Single, make, read, replace, take}
error Error { include mem.Error, include mem.ArenaError, include mem.PopError }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let bytes = try buffer.reserve(u8, mut space, 2)
    mut held = try make(mut heap, move bytes)
    OPERATION
}
'''
        for operation, code in (
            ('let b = read(held) let value = try take(move held) print(b.len)', 'E172'),
            ('let b = read(held) let value = replace(mut held, try buffer.reserve(u8, mut heap, 2)) print(b.len)', 'E172'),
            ('let value = try take(move held) print(read(held).len)', 'E160'),
            ('let value = try take(move held) arena_reset(mut space) print(value.len)', 'E172'),
            ('let nested = try make(mut heap, move held) arena_reset(mut space) print(read(read(nested)).len)', 'E172'),
            ('let old = replace(mut held, try buffer.reserve(u8, mut heap, 2)) '
             'arena_reset(mut space) print(old.len)', 'E172'),
            ('let loan = read(held) arena_reset(mut space) print(loan.len)', 'E172'),
            ('print(held.slot.len)', 'E206'),
        ):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as work:
                shutil.copy(EXAMPLE / 'single.crk', work)
                path = Path(work) / 'main.crk'
                path.write_text(source.replace('OPERATION', operation))
                with self.assertRaises(Fault) as caught:
                    checked(path)
                self.assertEqual(caught.exception.diagnostic.code, code)

"""Disjoint field borrows: one field of a value is iterated while another
field, whose path differs at the first divergence, is read, written or
mutably borrowed. Overlapping paths keep E112."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests' / 'pass' / 'field-borrows.crk'
TYPES = """import "base:mem"
error Error { include mem.Error }
type Pair { left: Buffer(i32), right: Buffer(i32), count: i32 }
fn bump(total: mut i32) { total += 1 }
"""


class FieldBorrowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def compile(self, body):
        path = self.root / 'main.crk'
        path.write_text(TYPES + body)
        return checked(path)

    def rejected(self, body, codes=('E112',)):
        with self.assertRaises(Fault, msg=body) as caught:
            self.compile(body)
        self.assertIn(caught.exception.diagnostic.code, codes, caught.exception.diagnostic)

    def test_fixture_matches_on_every_backend(self):
        expected = ['9', '21', '6', '1']
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     capture_output=True, text=True, cwd=ROOT)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertEqual(run.stdout.splitlines()[:4], expected)

    def test_call_and_alias_fixtures_match_on_every_backend(self):
        fixtures = {'field-borrow-call-arguments.crk': ['20', '4', '4', '3', '3', '21'],
                    'field-borrow-element-aliases.crk': ['73', '3', '15', '38', '18']}
        for name, expected in fixtures.items():
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(fixture=name, backend=backend):
                    run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, ROOT / 'tests' / 'pass' / name],
                                         capture_output=True, text=True, cwd=ROOT)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    self.assertEqual(run.stdout.splitlines()[:len(expected)], expected)

    def test_disjoint_fields_are_admitted(self):
        start = 'fn main() -> Error!void { mut heap = system_allocator() mut p = Pair { left: try buffer.fill(mut heap, 2, 1), right: try buffer.fill(mut heap, 2, 2), count: 0 } '
        for statement in ['item += p.right[0]', 'p.count += item', 'bump(mut p.count)',
                          'p.right[1] = item', 'try buffer.push(mut p.right, 7)',
                          'for mut other in p.right { other += item }', 'for other in p.right { item += other }']:
            with self.subTest(statement=statement):
                self.compile(start + f'for mut item in p.left {{ {statement} }} return }}\n')
        self.compile(start + 'for value in p.left { p.count += value } return }\n')

    def test_overlapping_paths_keep_exclusivity(self):
        start = 'fn main() -> Error!void { mut heap = system_allocator() mut p = Pair { left: try buffer.fill(mut heap, 2, 1), right: try buffer.fill(mut heap, 2, 2), count: 0 } '
        for statement in ['item += p.left[0]', 'print(p.left.len)', 'let q = move p',
                          'try buffer.push(mut p.left, 1)', 'for mut other in p.left { other += 1 }']:
            with self.subTest(statement=statement):
                self.rejected(start + f'for mut item in p.left {{ {statement} }} return }}\n', ('E112', 'E172', 'E160'))
        self.rejected(start + 'for value in p.left { p.left[0] = value } return }\n')

    def test_call_arguments_with_disjoint_paths_are_admitted(self):
        start = 'fn main() -> Error!void { mut heap = system_allocator() mut p = Pair { left: try buffer.fill(mut heap, 2, 1), right: try buffer.fill(mut heap, 2, 2), count: 0 } '
        for statement in ['bump(mut p.count)', 'try buffer.push(mut p.right, p.left[0])',
                          'for mut item in p.left { try buffer.push(mut p.right, item) }',
                          'for mut item in p.left { add(mut p.count, item) }',
                          'sum_into(p.left, mut p.count)',
                          'for mut item in p.left { swap(mut item, mut p.count) }',
                          'add(mut p.count, p.count)', 'add(mut p.count, p.left[p.count as usize])',
                          'try buffer.push(mut p.right, p.right[0])']:
            with self.subTest(statement=statement):
                self.compile('fn add(total: mut i32, by: i32) { total += by }\n'
                             'fn sum_into(xs: []i32, total: mut i32) { for x in xs { total += x } }\n'
                             'fn swap(a: mut i32, b: mut i32) { a += b }\n' + start + statement + ' return }\n')

    def test_call_arguments_with_overlapping_paths_are_rejected(self):
        start = 'fn main() -> Error!void { mut heap = system_allocator() mut p = Pair { left: try buffer.fill(mut heap, 2, 1), right: try buffer.fill(mut heap, 2, 2), count: 0 } '
        for statement in ['show(mut p.count, p.count)', 'add(mut p.count, p.left[next(mut p)])',
                          'try buffer.push(mut p.right, buffer.pop(mut p.right) catch 0)',
                          'for mut item in p.left { try buffer.push(mut p.left, item) }']:
            with self.subTest(statement=statement):
                self.rejected('fn add(total: mut i32, by: i32) { total += by }\n'
                              'fn show(total: mut i32, by: ref i32) { total += by }\n'
                              'fn next(p: mut Pair) -> usize { p.count += 1 return 0 }\n' + start + statement + ' return }\n',
                              ('E112', 'E172'))

    def test_iteration_through_element_aliases_blocks_only_the_walked_path(self):
        types = ('type Holder { items: Buffer(Pair), tag: i32 }\nfn reset(h: mut Holder) { h.tag = 0 }\n'
                 'fn reset_count(count: mut i32, to: i32) { count = to }\n')
        for body in ['for pair in h.items { h.tag += pair.count }',
                     'for mut pair in h.items { for mut x in pair.left { x += pair.count + h.tag } }',
                     'for mut pair in h.items { for mut x in pair.left { pair.count += x } }',
                     'for mut pair in h.items { reset_count(mut pair.count, pair.left[0]) }',
                     'for mut pair in h.items { reset_count(mut pair.count, pair.count) }']:
            with self.subTest(body=body):
                self.compile(types + f'fn f(h: mut Holder) {{ {body} }}\nfn main() -> Error!void {{ return }}\n')
        for body in ['for pair in h.items { h.tag += pair.count\n reset(mut h) }',
                     'for mut pair in h.items { for mut x in pair.left { x += pair.left[0] } }',
                     'for mut pair in h.items { for mut x in pair.left { x += h.items[0].count } }',
                     'for mut pair in h.items { reset_count(mut pair.count, h.items[0].count) }']:
            with self.subTest(body=body):
                self.rejected(types + f'fn f(h: mut Holder) {{ {body} }}\nfn main() -> Error!void {{ return }}\n',
                              ('E112', 'E172'))


if __name__ == '__main__':
    unittest.main()

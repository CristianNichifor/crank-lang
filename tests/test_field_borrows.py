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
                    'field-borrow-element-aliases.crk': ['73', '3', '15', '38', '18'],
                    'field-borrow-view-record.crk': ['3', '18', '43', '63', '7 7 5', '7'],
                    'range-loop-owner-return.crk': ['5', '4'],
                    'field-borrow-local-ref.crk': ['8', '63', '64', '3', '2'],
                    'leaving-loop-returns-text.crk': ['2', '4', '33'],
                    'field-borrow-mut-slice.crk': ['3 3 4', '66 67 7', '4 9 5 5', '3', '12 10 11 6'],
                    'inner-call-argument.crk': ['21 1 1', '21 2 2', '3 3', '404', '552', '5540', '22 4043 3', '253', '38016', '65 1', '42', '3']}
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
                          'for mut item in p.left { try buffer.push(mut p.left, item) }']:
            with self.subTest(statement=statement):
                self.rejected('fn add(total: mut i32, by: i32) { total += by }\n'
                              'fn show(total: mut i32, by: ref i32) { total += by }\n'
                              'fn next(p: mut Pair) -> usize { p.count += 1 return 0 }\n' + start + statement + ' return }\n',
                              ('E112', 'E172'))

    def test_inner_calls_may_change_what_the_outer_call_lends(self):
        types = ('type Part { own: Buffer(u8), at: usize }\ntype State { own: Buffer(u8), part: Part, at: usize, parts: Buffer(Part) }\n'
                 'type Size { a: usize, b: bool }\n'
                 'fn next(s: mut State) -> usize { s.at += 1 return s.at }\nfn size(s: mut State) -> Size { return Size { a: next(mut s), b: true } }\n'
                 'fn head(s: mut State) -> Part { return buffer.swap_remove(mut s.parts, 0) }\n'
                 'fn step(at: mut usize) -> usize { at += 1 return at }\nfn len(b: ref Buffer(u8)) -> usize { return b.len }\n'
                 'fn text(s: mut State, n: usize) -> usize { return n }\n'
                 'fn grow(b: mut Buffer(u8), n: usize) {}\nfn add(at: mut usize, n: usize) -> usize { at += n return at }\nfn sized(at: mut usize, n: Size) {}\n'
                 'fn fill(b: mut []u8, n: usize) -> usize { return n }\nfn late(n: usize, b: mut Buffer(u8)) {}\n'
                 'fn keep(at: mut usize, b: Part) {}\n'
                 'fn seen(at: mut usize, b: ref Buffer(u8), n: usize) {}\nfn cell(b: mut u8, n: usize) {}\nfn eat(s: State) -> usize { return s.at }\n'
                 'fn two(a: mut Buffer(u8), b: mut Buffer(u8)) -> usize { return 1 }\n')
        for call in ['grow(mut s.own, next(mut s))', 'grow(mut s.part.own, next(mut s) + next(mut s))', 'add(mut s.at, step(mut s.at))',
                     'add(mut s.at, add(mut s.part.at, next(mut s)))', 'sized(mut s.at, size(mut s))', 'late(next(mut s), mut s.own)',
                     'add(mut s.at, add(mut s.part.at, len(s.own)))', 'add(mut s.at, fill(mut s.own[0..], s.at))',
                     'buffer.push(mut s.own, next(mut s) as u8) catch return', 'add(mut s.at, step(mut s.parts[s.at].at))']:
            with self.subTest(call=call):
                self.compile(types + f'fn f(s: mut State) {{ {"" if "push" in call else "let _n = " if call.startswith("add") else ""}{call} }}\nfn main() {{}}\n')
        for call in ['cell(mut s.own[0], next(mut s))', 'grow(mut s.parts[0].own, next(mut s))', 'let _n = fill(mut s.own, next(mut s))',
                     'let _n = fill(mut s.own[0..], next(mut s))', 'seen(mut s.at, s.own, next(mut s))', 'keep(mut s.at, head(mut s))',
                     'grow(mut s.own, two(mut s.own, mut s.own))', 'let _n = add(mut s.at, fill(mut s.own, next(mut s)))',
                     'let v = view(s.own) grow(mut s.part.own, next(mut s)) print(v[0])', 'buffer.push(mut s.parts[0].own, next(mut s) as u8) catch return',
                     'let _n = buffer.replace(mut s.own, 0, next(mut s) as u8)']:
            with self.subTest(call=call):
                self.rejected(types + f'fn f(s: mut State) {{ {call} }}\nfn main() {{}}\n', ('E112', 'E172'))
        self.rejected(types + 'fn f(t: State) { mut s = move t grow(mut s.own, eat(move s)) }\nfn main() {}\n', ('E112', 'E160'))

    def test_each_checker_alone_refuses_an_inner_call_that_moves_the_place(self):
        from unittest import mock
        from crank_lang.frontend.frontend import Checker
        from crank_lang.semantics.origins import Origins
        types = ('type Row { own: Buffer(u8), at: usize }\ntype State { own: Buffer(u8), rows: Buffer(Row), at: usize }\n'
                 'fn next(s: mut State) -> usize { buffer.truncate(mut s.own, 0) s.at += 1 return s.at }\n'
                 'fn grow(b: mut Buffer(u8), n: usize) {}\nfn cell(b: mut u8, n: usize) {}\nfn fill(b: mut []u8, n: usize) {}\n'
                 'type Size { a: usize, b: bool }\nenum Item { Sized(Size), End }\nfn sized(b: mut u8, n: Size) {}\nfn item(b: mut u8, n: Item) {}\n')
        calls = {'sized(mut s.own[0], Size { a: next(mut s), b: true })': 'E172', 'item(mut s.own[0], Item.Sized(Size { a: 1, b: next(mut s) == 1 }))': 'E172',
                 'cell(mut s.own[0], next(mut s))': 'E172', 'grow(mut s.rows[0].own, next(mut s))': 'E172', 'fill(mut s.own, next(mut s))': 'E172',
                 'let row = mut s.rows[0] grow(mut row.own, next(mut s))': 'E172'}
        whole = lambda _, node, parameter: Origins.place_identity(None, node)
        for call, code in calls.items():
            source = types + f'fn f(s: mut State) {{ {call} }}\nfn main() {{}}\n'
            with self.subTest(call=call, without='origins'), mock.patch.object(Origins, 'fixed_owner', whole):
                self.rejected(source, ('E112', 'E172'))
            with self.subTest(call=call, without='checker'), mock.patch.object(Checker, 'lent_again', lambda *_: True):
                self.rejected(source, (code,))

    def test_fields_beside_views_are_apart(self):
        types = ('type Part { text: []u8, own: Buffer(u8) }\ntype State { text: []u8, name: str, at: usize, own: Buffer(u8), part: Part }\n'
                 'type Writer { out: mut []u8, text: []u8, at: usize, own: Buffer(u8) }\n'
                 'fn grow(b: mut Buffer(u8), t: []u8) {}\nfn late(t: []u8, b: mut Buffer(u8)) {}\nfn move_on(at: mut usize, t: []u8) {}\n'
                 'fn renew(part: mut Part, b: mut Buffer(u8)) {}\nfn named(at: mut usize, s: str) {}\n'
                 'fn put(out: mut []u8, t: []u8) {}\nfn fill(out: mut []u8, at: mut usize) {}\nfn whole(w: mut Writer, t: []u8) {}\n')
        for call in ['grow(mut s.own, s.text)', 'late(s.text, mut s.own)', 'grow(mut s.own, s.part.text)', 'grow(mut s.part.own, s.part.text)',
                     'grow(mut s.own, s.part.own)', 'renew(mut s.part, mut s.own)', 'named(mut s.at, s.name)', 'late(s.text[s.at..], mut s.own)',
                     'grow(mut s.own, s.text[1..])', 'move_on(mut s.at, s.text[0..s.text.len])', 'grow(mut w.own, w.text)', 'move_on(mut w.at, w.own)',
                     'grow(mut w.own, w.out)', 'move_on(mut w.at, w.out[0..])', 'put(mut w.out, w.text)', 'put(mut w.out[1..], w.own)', 'fill(mut w.out, mut w.at)']:
            with self.subTest(call=call):
                self.compile(types + f'fn f(s: mut State, w: mut Writer) {{ {call} }}\nfn main() {{}}\n')
        for call in ['grow(mut s.own, s.own)', 'renew(mut s.part, mut s.part.own)', 'grow(mut s.part.own, s.part.own[1..])',
                     'put(mut w.out, w.out)', 'put(mut w.out, w.out[1..])', 'whole(mut w, w.out)', 'move_on(mut s.at, s.text[s.at..])']:
            with self.subTest(call=call):
                self.rejected(types + f'fn f(s: mut State, w: mut Writer) {{ {call} }}\nfn main() {{}}\n', ('E112', 'E172'))

    def test_no_other_field_reaches_what_a_mut_slice_field_writes(self):
        types = ('type In { text: []u8 }\ntype Writer { out: mut []u8, text: []u8 }\ntype Deep { out: mut []u8, part: In }\n'
                 'fn keep(out: mut []u8, text: []u8) -> Writer { return Writer { out, text } }\n')
        for body, codes in {
                'mut w = Writer { out: d[0..], text: d[0..] } w.out[0] = 1': ('E172',),
                'mut w = Writer { out: d[0..2], text: d[1..3] } w.out[0] = 1': ('E172',),
                'let v = d[0..] mut w = keep(mut d, v) w.out[0] = 1 print(w.text[0])': ('E172',),
                'mut w = Deep { out: d[0..], part: In { text: e[0..] } } let v = d[0..] w.part = In { text: v } w.out[0] = 1': ('E172',),
                'mut w = Writer { out: d[0..], text: e[0..] } let v = d[0..] w.text = v': ('E245',),
                'mut w = Writer { out: d[0..], text: e[0..] } put(mut w.out, d[0..]) w.out[0] = 1': ('E112',),
                'mut w = Writer { out: d[0..], text: e[0..] } put(mut d, w.text) w.out[0] = 1': ('E112',)}.items():
            with self.subTest(body=body):
                self.rejected(types + f'fn put(out: mut []u8, text: []u8) {{}}\nfn main() {{ mut d = [3]u8 {{ 1, 2, 3 }} let e = [3]u8 {{ 4, 5, 6 }} {body} }}\n', codes)
        for call in ['w.part = In { text: view("ab") }', 'w.part = made(w.out)']:
            source = types + f'fn made(t: []u8) -> In {{ return In {{ text: t }} }}\nfn f(w: mut Deep) {{ {call} }}\nfn main() {{}}\n'
            with self.subTest(call=call):
                self.rejected(source, ('E245',)) if 'made' in call else self.compile(source)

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

"""Checked affine splits share a proof between calls and stored views."""
from itertools import product
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault, SliceBound, bound_at_most, transitive_orders
from crank_lang.semantics.affine import Affine
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests' / 'fixtures' / 'affine-subslices.crk'
HELPERS = '''
type Parts { head: mut []u8, tail: mut []u8 }
fn stamp(left: mut []u8, right: mut []u8) { right[0] = left[0] }
fn surround(a: []u8, b: []u8, out: mut []u8) { out[0] = a[0] + b[0] }
fn next(k: mut usize) -> usize { k += 1 return k }
'''


class AffineSubsliceTests(unittest.TestCase):
    def compile(self, source):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text(HELPERS + source + '\nfn main() {}\n')
            return checked(path)

    def rejected(self, source, code):
        with self.assertRaises(Fault, msg=source) as caught:
            self.compile(source)
        self.assertEqual(caught.exception.diagnostic.code, code, caught.exception.diagnostic)

    def test_order_matches_exhaustive_signed_and_unsigned_domains(self):
        domains = {'i': (-2, 1), 'u': (0, 3)}
        forms = []
        for a, b, c in product(range(-2, 3), repeat=3):
            terms = tuple((name, k) for name, k in [('i', a), ('u', b)] if k)
            bound = SliceBound(Affine(c, terms), {name: domains[name] for name, _ in terms})
            values = tuple(a * i + b * u + c for i, u in product(range(-2, 2), range(4)))
            forms.append((bound, values))
        for (low, left), (high, right) in product(forms, repeat=2):
            expected = all(x <= y for x, y in zip(left, right))
            self.assertEqual(bound_at_most(low, high), expected, (low, high))

    def test_splits_and_traps_across_backends(self):
        run = subprocess.run([sys.executable, ROOT / 'crank', 'test', FIXTURE, '--backend', 'all'],
                             cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count('6/6 tests passed'), 4, run.stdout)

    def test_guarded_splits_and_traps_across_backends(self):
        fixture = FIXTURE.with_name("guarded-subslices.crk")
        run = subprocess.run([sys.executable, ROOT / "crank", "test", fixture, "--backend", "all"],
                             cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count("7/7 tests passed"), 4, run.stdout)

    def test_guard_order_is_local_to_the_edge_and_bindings(self):
        header = "fn split(data: mut []u8, end: usize, start: usize) { "
        call = "stamp(mut data[0..end], mut data[start..])"
        for body in (
            "if end > start { CALL }",
            "if end <= start {} else { CALL }",
            "if end <= start { print(end) } CALL",
            "if end <= start { let end: usize = 5 CALL }",
            "if end <= start { let start: usize = 0 CALL }",
            "if end <= start { stamp(mut data[0..end + 1], mut data[start..]) }",
            "if end < start { stamp(mut data[0..end + 2], mut data[start..]) }",
            "mut cursor = end if cursor <= start { cursor += 1 stamp(mut data[0..cursor], mut data[start..]) }",
        ):
            with self.subTest(body=body):
                self.rejected(header + body.replace("CALL", call) + " }", "E112")
        self.rejected(header + "if end <= start { let pair = Parts { head: data[0..end + 1], tail: data[start..] } } }", "E172")

    def test_copy_and_chained_order_facts_follow_binding_identity(self):
        header = "fn split(data: mut []u8, a: usize, b: usize, c: usize) { "
        call = "stamp(mut data[0..a + 1], mut data[c..])"
        for body in (
            "if a < b and b <= c { CALL }",
            "if a >= b or b > c {} else { CALL }",
            "let mid = b if a < b { if mid <= c { CALL } }",
            "if a < b { let mid = b if mid <= c { CALL } }",
        ):
            with self.subTest(body=body):
                self.compile(header + body.replace("CALL", call) + " }")
        for body in (
            "if a < b or b <= c { CALL }",
            "if a >= b and b > c {} else { CALL }",
            "if a <= b { if b <= c { CALL } }",
            "if a < b { let b: usize = 0 if b <= c { CALL } }",
            "let mid = b if a < mid { let mid: usize = 0 if mid <= c { CALL } }",
            "mut cursor = b let mid = cursor if a < mid { cursor = 0 if cursor <= c { CALL } }",
            "if a < b and b <= c { let a = c CALL }",
            "let mid = b if a < mid and b <= c {} CALL",
        ):
            with self.subTest(body=body):
                self.rejected(header + body.replace("CALL", call) + " }", "E112")

    def test_checked_offsets_use_only_the_proved_direction_and_distance(self):
        header = "fn split(data: mut []u8, end: usize, start: usize) { "
        call = "stamp(mut data[0..end + 2], mut data[start..])"
        for body in (
            "if end + 3 <= start + 1 { CALL }",
            "if end < start - 1 { CALL }",
            "if start == 2 + end { CALL }",
            "if start != end + 2 {} else { CALL }",
            "if !(start <= end + 1) { CALL }",
            "if end + 2 <= start { let parts = Parts { head: data[0..end + 2], tail: data[start..] } }",
        ):
            with self.subTest(body=body):
                self.compile(header + body.replace("CALL", call) + " }")
        for body in (
            "if end + 2 <= start + 1 { CALL }",
            "if end <= start - 1 { CALL }",
            "if start + 2 == end { CALL }",
            "if end + 2 != start { CALL }",
            "if end + 2 == start {} else { CALL }",
            "if !(end + 2 > start and end == start) { CALL }",
            "if end + 2 <= start { let end = start CALL }",
            "if int.wrapping_add(end, 2) <= start { CALL }",
            "mut cursor = end if cursor + 2 <= start { cursor = start let end = cursor CALL }",
        ):
            with self.subTest(body=body):
                self.rejected(header + body.replace("CALL", call) + " }", "E112")
        self.rejected(header + "if end + 2 <= start { let parts = Parts { head: data[0..end + 3], tail: data[start..] } } }", "E172")

    def test_transitive_distance_is_valid_in_small_domains(self):
        for gaps in product((0, 1, 2), repeat=3):
            edges = list(zip("abc", "bcd", gaps))
            orders = transitive_orders(edges[::-1])
            self.assertIn(("a", "d", sum(gaps)), orders)
            for vals in product(range(4), repeat=4):
                if all(vals[i] + gaps[i] <= vals[i + 1] for i in range(3)):
                    values = dict(zip("abcd", vals))
                    self.assertTrue(all(values[a] + gap <= values[b] for a, b, gap in orders))

    def test_ordered_affine_proofs_never_accept_overlap(self):
        domain = range(-2, 3)
        for a, b, delta, gap in product(range(-2, 3), range(-2, 3), range(-2, 3), (0, 1)):
            bounds = {"x": (-2, 2), "y": (-2, 2)}
            low = SliceBound(Affine(delta, (("x", a),)), bounds)
            high = SliceBound(Affine(0, (("y", b),)), bounds)
            if bound_at_most(low, high, [("x", "y", gap)]):
                self.assertTrue(all(delta + a * x <= b * y for x, y in product(domain, repeat=2) if x + gap <= y))

    def test_calls_and_fields_require_a_proof_for_the_entire_range(self):
        for end, start in (
            ('k + k + 1', '2 * k'),               # one byte overlaps
            ('k + 1', 'j + 1'),                    # independent parameters
            ('k + 1', 'k + 1 + delta'),            # signed delta can be negative
            ('i + 1', '1 + i'),                    # mutable name
            ('k + i - i', 'k'),                    # even cancelled mutable reads
            ('k + (i - i) * k', 'k'),              # cancellation inside a product
            ('next(mut i)', 'next(mut i)'),        # calls can change their answer
            ('int.wrapping_add(k, 1)', 'k + 1'),   # modular arithmetic
            ('k * j', 'j * k'),                    # nonlinear
            ('data.len - k', 'data.len - k - 1'),
            ('other.len + 1', '1 + other.len'),    # only the named base's length
        ):
            signed = 'i32' if 'delta' in start else 'usize'
            header = f'fn use_parts(data: mut []u8, other: []u8, k: {signed}, j: usize, delta: i32) {{ mut i: usize = 0\n'
            left, right = f'data[0..{end}]', f'data[{start}..]'
            with self.subTest(end=end, start=start, site='call'):
                self.rejected(header + f'stamp(mut {left}, mut {right}) }}', 'E112')
            with self.subTest(end=end, start=start, site='record'):
                self.rejected(header + f'let parts = Parts {{ head: {left}, tail: {right} }} }}', 'E172')

    def test_limits_keep_a_single_slice_legal_and_overlap_conservative(self):
        too_large = 'k' + ' * 2' * 63
        self.compile('fn inspect(data: []u8) { print(data.len) }\n'
                     f'fn one(data: mut []u8, k: usize) {{ inspect(data[0..{too_large}]) }}')
        self.rejected(f'fn two(data: mut []u8, k: usize) {{ stamp(mut data[0..{too_large}], mut data[{too_large}..]) }}',
                      'E112')
        self.rejected('''
const LIMIT: usize = 2147483648
fn wide(data: mut []u8, k: usize) {
    stamp(mut data[0..k], mut data[LIMIT..])
}
''', 'E112')

    def test_split_does_not_exempt_another_descriptor_of_the_same_storage(self):
        for earlier in ('backing[2..], out[0..1]', 'out[0..1], backing[2..]', 'out[0..1], backing'):
            with self.subTest(earlier=earlier):
                self.rejected(f'''
fn redirected(out: mut []u8) {{
    mut backing = [5]u8 {{ repeat 1 }}
    out = backing[1..]
    surround({earlier}, mut out[1..])
}}
''', 'E172')

    def test_outer_call_keeps_its_loan_during_a_nested_split(self):
        self.rejected('''
fn copy_one(left: []u8, right: mut []u8) -> usize {
    right[0] = left[0]
    return right.len
}
fn show(original: []u8, n: usize) { print(original[0], n) }
fn redirected(out: mut []u8, k: usize) {
    mut backing = [5]u8 { repeat 1 }
    out = backing[1..]
    show(backing[2..], copy_one(out[0..1 + k], mut out[k + 1..]))
}
''', 'E172')

    def test_affine_split_cannot_escape_or_release_a_live_origin(self):
        self.rejected('''
fn escape(out: mut []u8, k: usize) -> Parts {
    mut local = [5]u8 { repeat 0 }
    return Parts { head: local[0..k + 1], tail: local[1 + k..] }
}
''', 'E713')
        self.rejected('''
fn pinned(out: mut []u8, k: usize) {
    mut parts = Parts { head: out[0..k + 1], tail: out[1 + k..] }
    out[0] = 0
    parts.tail[0] = 1
}
''', 'E715')


if __name__ == '__main__':
    unittest.main()

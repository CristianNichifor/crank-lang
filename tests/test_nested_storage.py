"""Nested storage admission: finite composition, exact height limit, order independence.

Height counts every child edge (record field, enum payload, array element, Buffer
element). Scalars, bool, empty records and unit variants have height 0. A storage
element (the T of a queried Buffer(T)) may have intrinsic height at most 64. For
L0 { bytes: Buffer(u8) } height is 2 and Lk { rows: Buffer(L(k-1)) } is 2k + 2.
"""
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import compile_source

LIMIT = 64
HEADER = 'import "base:mem"\nerror Error { include mem.Error }\n'


def chain(n, top_down=False):
    decls = ["type L0 { bytes: Buffer(u8) }"] + [
        f"type L{k} {{ rows: Buffer(L{k - 1}) }}" for k in range(1, n + 1)]
    return HEADER + "\n".join(reversed(decls) if top_down else decls) + "\n"


def use(*types):
    body = " ".join(f"let r{i} = try buffer.reserve({ty}, mut heap, 0)" for i, ty in enumerate(types))
    return f"fn main() -> Error!void {{ mut heap = system_allocator() {body} return }}\n"


def codes(source):
    return [d.code for d in compile_source(source)[-1]]


class NestedStorageHeightTests(unittest.TestCase):
    def accepted(self, source):
        self.assertEqual(codes(source), [], source)

    def overflow(self, source):
        # One diagnostic at the element use; no cascade from the same overflow.
        self.assertEqual(codes(source), ['E183'], source)

    def test_chain_boundary_is_exact_and_order_independent(self):
        for top_down in (False, True):
            with self.subTest(top_down=top_down):
                self.accepted(chain(31, top_down) + use('L31'))
                self.overflow(chain(32, top_down) + use('L32'))

    def test_single_edge_wrappers_pin_64_and_65(self):
        for top_down in (False, True):
            base = chain(31, top_down)
            with self.subTest(top_down=top_down):
                # L30 = 62; Mid = 63; Top = 64.
                self.accepted(base + 'type Mid { inner: L30 } type Top { inner: Mid }\n' + use('Top'))
                # L31 = 64; Over = 65.
                self.overflow(base + 'type Over { inner: L31 }\n' + use('Over'))

    def test_shared_subtype_reached_at_two_depths(self):
        # S = L20 (42). Shallow = 43. Deep adds 23 edges above S: 65.
        wrappers = "".join(f"type D{k} {{ inner: D{k - 1} }}\n" for k in range(1, 23))
        source = chain(20) + "type Shallow { s: L20 }\ntype D0 { s: L20 }\n" + wrappers
        source += "type Deep { inner: D22 }\n"
        for order in (('Shallow', 'Deep'), ('Deep', 'Shallow')):
            with self.subTest(order=order):
                self.overflow(source + use(*order))
        self.accepted(source + use('Shallow', 'D21'))

    def test_diamonds_take_the_longest_path(self):
        base = chain(31)
        self.accepted(base + 'type D { a: L30, b: L30 }\n' + use('D'))
        self.overflow(base + 'type D { a: L30, b: L30 } type E { x: D, y: L31 }\n' + use('E'))

    def test_zero_length_arrays_and_enum_payloads_count_edges(self):
        base = chain(31)
        self.accepted(base + 'type Z { z: [0]L30 }\n' + use('Z'))
        self.overflow(base + 'type Z { z: [0]L31 }\n' + use('Z'))
        self.accepted(base + 'enum Opt { None, Some(L30) } type H { o: Opt }\n' + use('H'))
        self.overflow(base + 'enum Opt { None, Some(L31) }\n' + use('Opt'))
        # Unit variants and empty records have height 0.
        self.accepted('import "base:mem"\nerror Error { include mem.Error }\ntype Empty {} enum Flag { A, B } type R { e: Empty, f: Flag, b: Buffer(u8) }\n' + use('R'))

    def test_declared_buffer_field_of_overflowing_element(self):
        self.accepted(chain(31) + 'type Ok { rows: Buffer(L31) }\nfn main() {}\n')
        self.overflow(chain(32) + 'type Bad { rows: Buffer(L32) }\nfn main() {}\n')

    def test_generic_specialization_checks_the_substituted_element(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'main.crk'
            prefix = 'import "core:owned_list"\n' + chain(32)
            # List(T) adds its own generic-data storage levels; stay well inside them.
            path.write_text(prefix + 'fn main() -> Error!void { mut heap = system_allocator() let l = try owned_list.new(L20, mut heap) return }\n')
            checked(path)
            path.write_text(prefix + 'fn main() -> Error!void { mut heap = system_allocator() let l = try owned_list.new(L32, mut heap) return }\n')
            with self.assertRaises(Exception) as caught:
                checked(path)
            self.assertEqual(getattr(getattr(caught.exception, 'diagnostic', None), 'code', None), 'E183')

    def test_buffer_element_and_generic_layout_limits_intersect(self):
        # Root decision: the Buffer element height limit (64) and the independent
        # generic_data whole-layout limit (64) are both kept. List(T) adds its own
        # record and Buffer levels to the generic guard, so a maximal element that
        # buffer.reserve accepts directly does not fit inside List.
        self.accepted(chain(31) + use('L31'))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'main.crk'
            path.write_text('import "core:owned_list"\n' + chain(31)
                            + 'fn main() -> Error!void { mut heap = system_allocator() let l = try owned_list.new(L31, mut heap) return }\n')
            with self.assertRaises(Exception) as caught:
                checked(path)
            self.assertEqual(getattr(getattr(caught.exception, 'diagnostic', None), 'code', None), 'E183')

    def test_excessive_depth_is_a_diagnostic_not_a_host_recursion_error(self):
        for top_down in (False, True):
            with self.subTest(top_down=top_down):
                self.overflow(chain(3000, top_down) + use('L3000'))

    def test_all_unit_enum_has_height_zero_and_owning_payloads_count(self):
        base = chain(31)
        self.accepted(base + 'enum Flag { A, B, C } type R { f: Flag, inner: Buffer(L30) }\n' + use('R'))
        self.overflow(base + 'enum Hold { A, Many(Buffer(L31)) }\n' + use('Hold'))

    def test_recursive_storage_is_excluded_in_any_order(self):
        for source in ['type Node { id: i32, rows: Buffer(Node) }',
                       'enum Tree { Leaf, Branch(Buffer(Tree)) }',
                       'type A { bs: Buffer(B) } type B { xs: [1]Buffer(A) }',
                       'type B { xs: [1]Buffer(A) } type A { bs: Buffer(B) }',
                       'type Row { next: Link } enum Link { End, More(Buffer(Row)) }']:
            with self.subTest(source=source):
                found = codes(source + '\nfn main() {}\n')
                self.assertIn('E122', found)
                # The existing recursive-layout check may also report E121.
                self.assertLessEqual(set(found), {'E121', 'E122'})


if __name__ == '__main__':
    unittest.main()

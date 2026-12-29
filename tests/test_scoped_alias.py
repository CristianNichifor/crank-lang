"""Scoped mutable aliases (docs/reference/operational-contract.md section 13).

`let a = mut PLACE` binds a write-through alias for the rest of its lexical
block. While it, or any alias reborrowed from it, is in scope, every ancestor
authority is suspended: the root and intermediate aliases cannot be read,
written, moved or reallocated. The language has no bare blocks, so tests scope
aliases with `if true { ... }`. Copies of copyable values read through an alias
are ordinary values; owning values never leave an alias.
"""
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter

TYPES = """import "base:mem"
error Error { include mem.Error, include mem.PopError, Stop = "stop" }
type Inner { v: i32 }
type Mid { inner: Inner, w: i32 }
type Outer { mid: Mid, z: i32 }
type Point { x: i32, y: i32 }
type Row { cells: Buffer(u8), n: i32 }
fn at(i: usize) -> usize {
    print(i)
    return i
}
// One initialized byte with spare capacity, so pushes through aliases succeed.
fn row(n: i32) -> Error!Row {
    mut heap = system_allocator()
    mut cells = try buffer.reserve(u8, mut heap, 4)
    try buffer.push(mut cells, 0)
    return Row {cells: move cells, n: n}
}
fn rows() -> Error!Buffer(Row) {
    mut heap = system_allocator()
    mut out = try buffer.reserve(Row, mut heap, 4)
    try buffer.push(mut out, try row(1))
    try buffer.push(mut out, try row(2))
    return move out
}
"""


class ScopedAliasTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def compile(self, source):
        path = self.root / 'main.crk'
        path.write_text(TYPES + source)
        return checked(path)

    def run_main(self, source):
        lines = []
        vm = Interpreter(self.compile(source), lines.append)
        vm.run('main')
        return lines, vm.live

    def rejected(self, source, codes=('E172',)):
        with self.assertRaises(Fault, msg=source) as caught:
            self.compile(source)
        self.assertIn(caught.exception.diagnostic.code, codes, caught.exception.diagnostic.message)

    # Positive behaviour; each alias ends with its block.
    def test_write_through_and_copyable_copies(self):
        lines, live = self.run_main("""fn main() {
    mut p = Point {x: 1, y: 2}
    mut copied = 0
    mut o = Outer {mid: Mid {inner: Inner {v: 4}, w: 0}, z: 0}
    mut snapshot = Inner {v: 0}
    if true {
        let a = mut p.x
        a += 5
        a = a * 2
        copied = a
        let q = mut o.mid.inner
        snapshot = q
        q.v = 9
    }
    print(p.x)
    print(copied + p.y)
    print(snapshot.v + o.mid.inner.v)
}
""")
        self.assertEqual((lines, live), (['12', '14', '13'], 0))

    def test_owning_element_place_evaluated_once(self):
        lines, live = self.run_main("""fn main() -> Error!void {
    mut rs = try rows()
    if true {
        let r = mut rs[at(1)]
        r.n += 10
        try buffer.push(mut r.cells, 7)
        r.n += r.cells.len as i32
    }
    print(live_allocations())
    print(rs[1].n)
    print(rs[1].cells.len)
    return
}
""")
        self.assertEqual((lines, live), (['1', '3', '14', '2'], 0))

    def test_alias_reborrows_into_mut_arguments(self):
        lines, live = self.run_main("""fn inc(v: mut i32) { v += 1 }
fn grow(b: mut Buffer(u8)) -> Error!void { try buffer.push(mut b, 4) return }
fn main() -> Error!void {
    mut p = Point {x: 1, y: 2}
    mut r = try row(0)
    if true {
        let a = mut p.x
        inc(mut a)
        inc(mut a)
        let c = mut r.cells
        try grow(mut c)
    }
    print(p.x)
    print(r.cells.len)
    return
}
""")
        self.assertEqual((lines, live), (['3', '2'], 0))

    def test_three_level_reborrow_restores_in_reverse(self):
        lines, live = self.run_main("""fn main() {
    mut o = Outer {mid: Mid {inner: Inner {v: 1}, w: 0}, z: 0}
    if true {
        let a = mut o.mid
        if true {
            let b = mut a.inner
            if true {
                let c = mut b.v
                c += 1
            }
            b.v += 10
        }
        a.w = a.inner.v
        a.inner.v += 100
    }
    o.z = o.mid.w
    print(o.mid.inner.v)
    print(o.z)
}
""")
        self.assertEqual((lines, live), (['112', '12'], 0))

    def test_owning_for_mut_iteration_with_a_disjoint_root(self):
        lines, live = self.run_main("""fn total(other: mut Buffer(Row)) -> i32 { return other.len as i32 }
fn main() -> Error!void {
    mut rs = try rows()
    mut spare = try rows()
    for mut r in rs {
        r.n += total(mut spare)
        try buffer.push(mut r.cells, 9)
    }
    print(live_allocations())
    print(rs[0].n + rs[1].n)
    print(rs[0].cells.len + rs[1].cells.len)
    return
}
""")
        # spare's last use is inside the loop, so only rs and its cells remain.
        self.assertEqual((lines, live), (['3', '7', '4'], 0))

    def test_alias_declared_inside_one_branch_or_loop_body(self):
        lines, live = self.run_main("""fn main() {
    mut p = Point {x: 0, y: 0}
    mut i = 0
    while i < 3 {
        let a = mut p.x
        a += 1
        i += 1
    }
    print(p.x)
    if i == 3 {
        let b = mut p.x
        b += 10
    } else {
        p.y = 5
    }
    if i == 4 {
        let c = mut p.y
        c += 1
    } else {
        p.y = 7
    }
    print(p.x + p.y)
}
""")
        self.assertEqual((lines, live), (['3', '20'], 0))

    def test_cleanup_order_runs_alias_defers_before_restoring_the_root(self):
        lines, live = self.run_main("""fn inc(v: mut i32) { v += 1 }
fn bump(p: mut Point, stop: bool) -> Error!void {
    defer print(p.x)
    let a = mut p.x
    defer inc(mut a)
    a += 1
    if stop { fail Error.Stop }
    a += 10
    return
}
fn main() {
    mut p = Point {x: 1, y: 0}
    print(bump(mut p, true) == fail_now())
    print(bump(mut p, false) == ok())
    print(p.x)
}
fn fail_now() -> Error!void { fail Error.Stop }
fn ok() -> Error!void { return }
""")
        # LIFO: the alias defer writes first, then the earlier defer reads the root.
        self.assertEqual((lines, live), (['3', 'true', '15', 'true', '15'], 0))

    def test_redirected_descriptor_keeps_its_roots(self):
        lines, live = self.run_main("""fn fill(s: mut []u8, r: mut Row) {
    if true {
        let c = mut r.cells
        s = c[0..1]
    }
    s[0] = 3
    print(r.cells[0])
}
fn main() -> Error!void {
    mut heap = system_allocator()
    mut r = try row(0)
    mut other = try buffer(u8, mut heap, 2)
    fill(mut other, mut r)
    print(other[0])
    return
}
""")
        self.assertEqual((lines, live), (['3', '0'], 0))
        helper = 'fn fill(s: mut []u8, r: mut Row) {{\n    if true {{\n        let c = mut r.cells\n        s = {}\n    }}\n    {}\n}}\nfn main() {{}}\n'
        # The redirected descriptor keeps the root after the granting alias ends.
        for body in ['print(r.n)\n    s[0] = 3', 'r.n = 1\n    s[0] = 3',
                     'if true {\n        let d = mut r.cells\n        d[0] = 1\n    }\n    s[0] = 3']:
            with self.subTest(body=body):
                self.rejected(helper.format('c[0..1]', body), ('E172',))
        # A read-only view gains no write permission by being sliced or redirected.
        self.rejected(helper.format('view(c)', 's[0] = 3'), ('E170', 'E171', 'E172'))
        self.rejected(helper.format('view(c)[0..1]', 's[0] = 3'), ('E170', 'E171', 'E172'))
        # A redirect on only one branch keeps the root conservatively after the join.
        joined = ('fn fill(s: mut []u8, r: mut Row, pick: bool) {\n    if pick {\n        let c = mut r.cells\n'
                  '        s = c[0..1]\n    }\n    print(r.n)\n    s[0] = 3\n}\nfn main() {}\n')
        self.rejected(joined, ('E172',))
        looped = ('fn fill(s: mut []u8, r: mut Row) {\n    mut i = 0\n    while i < 2 {\n        let c = mut r.cells\n'
                  '        s = c[0..1]\n        i += 1\n    }\n    print(r.n)\n    s[0] = 3\n}\nfn main() {}\n')
        self.rejected(looped, ('E172',))

    # Suspension and exclusivity.
    def test_suspended_authorities_are_rejected(self):
        cases = [
            # Lexical lifetime: the root stays locked even after the alias's last use.
            'let a = mut p.x a += 1 print(p.x)',
            'let a = mut p.x print(p.x) a += 1',
            'let a = mut p.x p.y = 3',
            'let a = mut p.x touch(mut p)',
            # The whole root is exclusive: sibling aliases overlap.
            'let a = mut p.x let b = mut p.y',
            # An alias declared before a branch locks the root in both branches.
            'let a = mut p.x if p.y > 0 { a += 1 } else { p.y = 5 }',
            'let a = mut p.x if true { a += 1 } else { print(p.y) }',
            # A loop body cannot reach a root locked outside it.
            'mut i = 0 let a = mut p.x while i < 2 { print(p.x) i += 1 }',
            'mut i = 0 while i < 2 { let a = mut p.x print(p.y) i += 1 }',
            # Three levels: every ancestor of a live child is suspended.
            'let a = mut o.mid if true { let b = mut a.inner a.w = 1 }',
            'let a = mut o.mid if true { let b = mut a.inner if true { let c = mut b.v print(b.v) } }',
            'let a = mut o.mid if true { let b = mut a.inner if true { let c = mut b.v print(a.w) } }',
            'let a = mut o.mid if true { let b = mut a.inner if true { let c = mut b.v print(o.z) } }',
        ]
        prefix = 'fn touch(p: mut Point) {}\nfn main() { mut p = Point {x: 1, y: 2} mut o = Outer {mid: Mid {inner: Inner {v: 1}, w: 0}, z: 0} '
        for body in cases:
            with self.subTest(body=body):
                self.rejected(prefix + body + ' }\n')

    def test_defer_authority_snapshot_across_joins(self):
        # Registered inside the alias's branch: locked parent. Registered before
        # the branch, or on the branch without the alias: allowed.
        self.rejected('fn main() { mut p = Point {x: 1, y: 2} if p.y > 0 { let a = mut p.x defer print(p.y) a += 1 } }\n')
        lines, live = self.run_main('fn main() { mut p = Point {x: 1, y: 2} if true { defer print(p.x) '
                                    'if p.y > 0 { let a = mut p.x a += 4 } else { defer print(p.y) } p.y += 1 } print(p.y) }\n')
        self.assertEqual((lines, live), (['5', '3'], 0))

    def test_inner_defer_cannot_name_a_suspended_parent(self):
        self.rejected('fn main() { mut p = Point {x: 1, y: 2} let a = mut p.x defer print(p.y) }\n')
        self.rejected('fn main() { mut o = Outer {mid: Mid {inner: Inner {v: 1}, w: 0}, z: 0} let a = mut o.mid '
                      'if true { let b = mut a.inner defer print(a.w) } }\n')

    def test_nested_alias_conflict_points_to_the_active_alias_after_its_last_use(self):
        source = """fn main() -> Error!void {
    mut records = try rows()
    let record = mut records[0]
    let count = mut record.n
    count += 1
    print(record.n)
}
"""
        with self.assertRaises(Fault) as caught:
            self.compile(source)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E172")
        self.assertIn("scoped mutable alias", diagnostic.message)
        self.assertEqual(diagnostic.token.text, "record")
        self.assertEqual([token.text for _, token in diagnostic.notes], ["records", "count"])
        self.assertIn("Use count", diagnostic.hint)
        self.assertIn("after the block ends", diagnostic.hint)
        self.assertEqual(self.run_main(source.replace("print(record.n)", "print(count)")), (["2"], 0))

    def test_redirected_slice_marks_live_storage_after_alias_block(self):
        source = """fn fill(chunk: mut []u8, record: mut Row) {
    if true {
        let cells = mut record.cells
        chunk = cells[0..1]
    }
    print(record.n)
    chunk[0] = 3
}
fn main() {}
"""
        with self.assertRaises(Fault) as caught:
            self.compile(source)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E172")
        self.assertIn("redirected slice", diagnostic.hint)
        self.assertEqual([(t.text, t.line - TYPES.count("\n")) for _, t in diagnostic.notes],
                         [("record", 1), ("chunk", 1), ("chunk", 7)])
        self.compile(source.replace("    print(record.n)\n    chunk[0] = 3", "    chunk[0] = 3\n    print(record.n)"))

    def test_redirected_slice_iteration_names_the_element_and_marks_the_loop(self):
        source = """fn visit(data: mut [2]u8, chunk: mut []u8) {
    chunk = data
    for mut byte in chunk {
        print(data[0])
    }
}
fn main() {}
"""
        with self.assertRaises(Fault) as caught:
            self.compile(source)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E172")
        self.assertIn("exclusive iteration", diagnostic.message)
        self.assertEqual(diagnostic.token.text, "data")
        self.assertEqual([token.text for _, token in diagnostic.notes], ["data", "for"])
        self.assertIn("Use byte", diagnostic.hint)
        self.compile(source.replace("print(data[0])", "print(byte)"))

    def test_storage_root_is_frozen_while_an_element_alias_lives(self):
        # Even a disjoint element (rs[1]) is reached through the locked root.
        for statement in ['try buffer.push(mut rs, try row(3))', 'let p = try buffer.pop(mut rs)',
                          'try buffer.grow(mut rs, 8)', 'let moved = move rs', 'print(rs.len)',
                          'print(rs[0].n)', 'print(rs[1].n)']:
            with self.subTest(statement=statement):
                self.rejected(f'fn main() -> Error!void {{ mut rs = try rows() let r = mut rs[0] {statement} return }}\n',
                              ('E172',))
        # E112 is the existing exclusive-iteration diagnostic.
        for statement in ['print(rs.len)', 'try buffer.push(mut rs, try row(3))',
                          'print(rs[0].n)', 'for mut q in rs { q.n += 1 }']:
            with self.subTest(loop=statement):
                self.rejected(f'fn main() -> Error!void {{ mut rs = try rows() for mut r in rs {{ {statement} }} return }}\n',
                              ('E112',))

    def test_owning_values_never_leave_an_alias(self):
        for statement, code in [('let taken = move r', 'E160'), ('let cells = move r.cells', 'E160'),
                                ('let Row {cells: c, n: k} = move r', 'E754'), ('let b = Box {row: move r}', 'E160'),
                                # Owning whole-value copies need a projection or a view.
                                ('let copy = r', 'E122'), ('let cells = r.cells', 'E122')]:
            with self.subTest(statement=statement):
                self.rejected('type Box { row: Row }\nfn main() -> Error!void { mut rs = try rows() let r = mut rs[0] '
                              f'{statement} return }}\n', (code,))
        self.rejected('fn main() -> Error!void { mut rs = try rows() for mut r in rs { let t = move r } return }\n',
                      ('E160',))
        self.rejected('fn keep(r: mut Row) -> Row { let a = mut r.cells return move r }\nfn main() {}\n',
                      ('E160',))
        # Copyable scalar fields of the same alias stay ordinary copies.
        lines, live = self.run_main('fn main() -> Error!void { mut rs = try rows() mut n = 0 '
                                    'if true { let r = mut rs[0] n = r.n + r.cells.len as i32 } print(n) return }\n')
        self.assertEqual((lines, live), (['2'], 0))

    def test_read_only_views_block_writes_through_aliases(self):
        self.rejected('fn main() -> Error!void { mut r = try row(1) let v = view(r.cells) '
                      'if true { let a = mut r.cells a[0] = 1 } print(v.len) return }\n')
        self.rejected('fn main() -> Error!void { mut r = try row(1) let a = mut r.cells let v = view(a) '
                      'try buffer.push(mut a, 1) print(v.len) return }\n')

    def test_alias_place_rules(self):
        self.rejected('fn main() { let p = Point {x: 1, y: 2} let a = mut p.x }\n', ('E110',))
        self.rejected('fn main() { let a = mut at(0) }\n', ('E122',))
        self.rejected('fn main() { mut p = Point {x: 1, y: 2} mut a = mut p.x }\n', ('E111',))
        self.rejected('fn main() { mut p = Point {x: 1, y: 2} if true { let a = mut p.x } a += 1 }\n', ('E101',))


if __name__ == '__main__':
    unittest.main()

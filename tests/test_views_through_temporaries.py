"""A view that a call reads out of a temporary keeps all that the temporary could show (Origins.call).

Each way to such a view, beside an argument that grows the buffer it shows. The ways to use one are
tests/reject/view-through-temporary-*.crk; what stays legal is tests/pass/view-through-temporaries.crk.
"""
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.frontend import Fault
from tools.checks.conformance import checked

HEAD = """import "base:mem"
error Error { include mem.Error, No }
type Doc { text: Buffer(u8) }
type Cur { s: []u8, n: u64 }
type Run { doc: ref Doc }
type Job { run: Run, n: u64 }
type Two { a: []u8, b: []u8 }
type Nest { c: Cur, d: Cur }
type Of(comptime T: Type) { s: []T }
enum Pay { Text([]u8), Both { a: []u8, b: []u8 }, Rec(Cur), None }
enum Opt(comptime T: Type) { Some(T), None }
fn cur(s: []u8) -> Cur { return Cur { s, n: 1 } }
fn of_doc(d: ref Doc) -> Cur { let s = view(d.text) return Cur { s, n: 1 } }
fn text(c: ref Cur) -> []u8 { return c.s }
fn again(c: ref Cur) -> Cur { return cur(c.s) }
fn two(a: []u8, b: []u8) -> Two { return Two { a, b } }
fn either(t: ref Two, left: bool) -> []u8 { if left { return t.a } return t.b }
fn nest(a: []u8, b: []u8) -> Nest { return Nest { c: cur(a), d: cur(b) } }
fn first(n: ref Nest) -> Cur { return n.c }
fn of(comptime T: Type, s: []T) -> Of(T) { return Of(T) { s } }
fn all(comptime T: Type, o: ref Of(T)) -> []T { return o.s }
fn may(s: []u8, n: u64) -> Error!Cur { if n == 0 { fail Error.No } return cur(s) }
fn may_text(c: ref Cur, n: u64) -> Error![]u8 { if n == 0 { fail Error.No } return c.s }
fn pay(s: []u8) -> Pay { return Pay.Text(s) }
fn both(a: []u8, b: []u8) -> Pay { return Pay.Both { a, b } }
fn shown(p: ref Pay) -> []u8 { match borrow p { Pay.Text(s) { return s } Pay.Both { a: _, b } { return b } Pay.Rec(c) { return c.s } Pay.None { return "" } } }
fn opt(s: []u8) -> Opt([]u8) { return Opt.Some(s) }
fn some(o: ref Opt([]u8)) -> []u8 { match borrow o { Opt.Some(s) { return s } Opt.None { return "" } } }
fn even(c: ref Cur, n: u64) -> []u8 { if n == 0 { return c.s } return odd(c, n - 1) }
fn odd(c: ref Cur, n: u64) -> []u8 { if n == 0 { return c.s } return even(c, n - 1) }
trait Shown { fn shown(self: ref Self) -> []u8 }
impl Shown for Cur { fn shown(self: ref Self) -> []u8 { return self.s } }
impl Shown for Doc { fn shown(self: ref Self) -> []u8 { return view(self.text) } }
fn through(x: ref dyn Shown) -> []u8 { return Shown.shown(x) }
fn run(doc: ref Doc) -> Run { return Run { doc: ref doc } }
fn bytes(r: ref Run) -> []u8 { return view(r.doc.text) }
fn doc_of(r: ref Run) -> ref Doc { return r.doc }
fn all_of(d: ref Doc) -> []u8 { return view(d.text) }
fn job(doc: ref Doc) -> Job { return Job { run: run(doc), n: 1 } }
fn run_of(j: ref Job) -> Run { return Run { doc: ref j.run.doc } }
fn may_run(doc: ref Doc, n: u64) -> Error!Run { if n == 0 { fail Error.No } return run(doc) }
fn grow(d: mut Doc) -> usize { for _ in 0..40 { buffer.push(mut d.text, 200) catch return 0 } return 0 }
fn show(v: []u8, n: usize) { print(v[0], n) }
fn make() -> Error!Doc { mut heap = system_allocator() return Doc { text: try buffer.fill(mut heap, 3, 1 as u8) } }
"""
SHOWN, OTHER = "view(d.text)", "view(kept.text)"
WAYS = {
    "a record": f"text(cur({SHOWN}))",
    "a record of a call by ref": "text(of_doc(d))",
    "a chain": f"text(again(again(cur({SHOWN}))))",
    "the second field": f"either(two({OTHER}, {SHOWN}), false)",
    "a nested record": f"text(first(nest({SHOWN}, {OTHER})))",
    "a field of a temporary": f"text(nest({SHOWN}, {OTHER}).c)",
    "a generic record": f"all(u8, of(u8, {SHOWN}))",
    "try": f"text(try may({SHOWN}, 1))",
    "try outside": f"(try may_text(cur({SHOWN}), 1))",
    "catch": f"(may_text(cur({SHOWN}), 1) catch \"\")",
    "an enum": f"shown(pay({SHOWN}))",
    "a constructor": f"shown(Pay.Text({SHOWN}))",
    "a payload with fields": f"shown(both({OTHER}, {SHOWN}))",
    "a record as payload": f"shown(Pay.Rec(cur({SHOWN})))",
    "an option": f"some(opt({SHOWN}))",
    "mutual recursion": f"even(cur({SHOWN}), 3)",
    "a trait method": f"Shown.shown(cur({SHOWN}))",
    "a trait view": "text(cur(through(dyn(Shown, ref d))))",
    "a reference field": "bytes(run(d))",
    "a literal with a reference": "bytes(Run { doc: ref d })",
    "a reference out of a record": "all_of(doc_of(run(d)))",
    "a record in a record": "bytes(run_of(job(d)))",
    "try of a reference field": "bytes(try may_run(d, 1))",
}


class TemporaryViewTests(unittest.TestCase):
    def test_a_write_sees_through_every_temporary(self):
        with tempfile.TemporaryDirectory() as folder:
            main = Path(folder) / "main.crk"
            for name, way in WAYS.items():
                with self.subTest(name):
                    main.write_text(HEAD + "fn work() -> Error!void { mut d = try make() let kept = try make() "
                                    f"show({way}, grow(mut d)) }}\nfn main() {{ }}\n", encoding="utf-8")
                    with self.assertRaises(Fault) as refused: checked(main)
                    self.assertEqual(refused.exception.diagnostic.code, "E172", refused.exception.diagnostic.message)


if __name__ == "__main__": unittest.main()

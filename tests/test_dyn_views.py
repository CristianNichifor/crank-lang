"""Call-scoped dynamic trait parameters obey ordinary declaration identity and loans."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower


TRAIT = """trait Shape { fn area(self: ref Self) -> i32 }
type Circle { a: i32 }
impl Shape for Circle { fn area(self: ref Self) -> i32 { return self.a } }
"""
CONSUME = "fn consume(s: ref dyn Shape) -> i32 { return Shape.area(s) }\n"


class DynamicViews(unittest.TestCase):
    def compile(self, source, library=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(source)
            if library:
                path.with_name("lib.crk").write_text(library)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                d = diagnostics[0]
                raise Fault(d.code, d.message, d.token, d.hint)
            return lower(checker)

    def rejected(self, source, code):
        with self.assertRaises(Fault) as raised:
            self.compile(source)
        self.assertEqual(raised.exception.diagnostic.code, code, raised.exception.diagnostic)

    def test_distinct_receiver_is_not_a_record_even_when_its_base_is(self):
        for base, init in (("i32", "1"), ("Cell", "Cell { n: 1 }")):
            with self.subTest(base=base):
                self.rejected(f"""type Cell {{ n: i32 }}
distinct type Ticket = {base}
trait Read {{ fn get(self: ref Self, arg: Cell) -> i32 }}
impl Read for Ticket {{ fn get(self: ref Self, arg: Cell) -> i32 {{ return arg.n }} }}
fn main() {{
    let t = Ticket.wrap({init})
    let s: ref dyn Read = dyn(Read, ref t)
    print(Read.get(s, Cell {{ n: 2 }}))
}}""", "E228")

    def test_record_slots_require_plain_public_by_value_fields(self):
        for fields, mode in (("x: []u8", ""), ("x: Buffer(u8)", ""), ("x: Inner", "ref "),
                             ("private x: i32", ""), ("x: i32", "ref "), ("x: i32", "mut ")):
            with self.subTest(fields=fields, mode=mode):
                self.rejected("type Inner { v: i32 } type Arg { " + fields + " } "
                              "trait Use { fn read(self: ref Self, a: " + mode + "Arg) } "
                              "fn consume(s: ref dyn Use) {} fn main() {}", "E228")

    def test_every_level_requires_a_nonempty_plain_public_record(self):
        for inner in ("type Inner { private v: i32 }", "type Inner { x: Outer }",
                      "type Inner {}", "type Inner { x: []u8 }", "type Inner { x: Buffer(u8) }",
                      "type Inner { x: [2]i32 }", "type Inner { x: str }", "type Inner { x: Host }",
                      "distinct type Inner = i32", "enum Inner { One, Two }", "type Inner { x: Id(i32) }",
                      'import "base:cleanup"\ntype Inner { x: i32 } '
                      "impl cleanup.Cleanup for Inner { fn cleanup(self: mut Self) { print(self.x) } }"):
            with self.subTest(inner=inner):
                self.rejected(inner + " type Middle { x: Inner } type Outer { x: Middle } "
                              "trait Use { fn read(self: ref Self, a: Outer) } "
                              "fn consume(s: ref dyn Use) {} fn main() {}", "E228")

    def test_nested_width_counts_repeated_fields_and_scalar_siblings(self):
        fields = ", ".join(f"x{i}: i32" for i in range(499))
        source = ("type Half { " + fields + " } type Batch { left: Half, right: Half } "
                  "trait Use { fn read(self: ref Self, a: Batch) } "
                  "fn consume(s: ref dyn Use) {} fn main() {}")
        self.compile(source)
        self.rejected(source.replace("a: Batch", "a: Batch, n: bool"), "E228")

    def test_nested_imported_arguments_preserve_depth_first_slot_order(self):
        library = """pub type Pair { z: i32, a: bool }
pub type Span { z: Pair, n: f64, a: Pair }
pub trait Shift { fn shift(self: ref Self, p: Span, add: i64) -> i64 }
pub type Point { x: i64 }
impl Shift for Point {
    fn shift(self: ref Self, p: Span, add: i64) -> i64 {
        return self.x + ((p.z.z - p.a.z) as i64) + (p.n as i64) + add
    }
}"""
        ir = self.compile("""import lib.{Pair, Span, Point, Shift}
fn call(s: ref dyn Shift, p: Span) -> i64 { return Shift.shift(s, p, 3) }
fn main() {
    let v = Point { x: 11 }
    let p = Span { a: Pair { a: true, z: 2 }, n: 5.0, z: Pair { z: 7, a: false } }
    print(call(dyn(Shift, ref v), p))
}""", library)
        lines = []
        Interpreter(ir, lines.append).run()
        self.assertEqual(lines, ["24"])
        view = next(record for key, record in ir.records.items() if key.startswith("dyn$"))
        self.assertEqual([ty.name for ty in view.children[1].attrs["type"].args],
                         ["EnvPtr", "i32", "bool", "f64", "i32", "bool", "i64"])

    def test_cleanup_and_excessive_record_expansion_are_rejected(self):
        self.rejected("""import "base:cleanup"
type Ticket { id: i32 }
impl cleanup.Cleanup for Ticket { fn cleanup(self: mut Self) { print(self.id) } }
trait Use { fn read(self: ref Self, t: Ticket) }
fn consume(s: ref dyn Use) {} fn main() {}""", "E228")
        fields = ", ".join(f"x{i}: i32" for i in range(500))
        self.rejected("type Batch { " + fields + " } "
                      "trait Use { fn read(self: ref Self, a: Batch, b: Batch) } "
                      "fn consume(s: ref dyn Use) {} fn main() {}", "E228")

    def test_record_siblings_require_independent_named_copies_in_either_order(self):
        for first in (True, False):
            params = "s: mut dyn Set, n: Cell" if first else "n: Cell, s: mut dyn Set"
            source = """type Cell { x: i32 }
trait Set { fn write(self: mut Self, n: Cell) }
impl Set for Cell { fn write(self: mut Self, n: Cell) { self = n } }
fn set(""" + params + """) { Set.write(mut s, n) }
fn main() { mut x = Cell { x: 1 } """
            for prefix, value, code in (("let y = x", "y", None), ("", "x", "E171"),
                                        ("let y = mut x", "y", "E172"), ("", "Cell { x: 0 }", "E171")):
                args = ["dyn(Set, mut x)", value]
                with self.subTest(first=first, value=value, prefix=prefix):
                    case = source + prefix + " set(" + ", ".join(args if first else args[::-1]) + ") }"
                    if code:
                        self.rejected(case, code)
                    else:
                        self.compile(case)

    def test_imported_record_slot_preserves_field_order_and_scalar_abi(self):
        library = """pub type Pair { z: i32, a: i32 }
pub trait Shift { fn shift(self: ref Self, p: Pair) -> i32 }
pub type Point { x: i32 }
impl Shift for Point {
    fn shift(self: ref Self, p: Pair) -> i32 { return self.x + p.z - p.a }
}"""
        ir = self.compile("""import lib.{Pair, Point, Shift}
fn call(s: ref dyn Shift, p: Pair) -> i32 { return Shift.shift(s, p) }
fn main() {
    let v = Point { x: 11 }
    let p = Pair { a: 2, z: 7 }
    print(call(dyn(Shift, ref v), p))
}""", library)
        lines = []
        Interpreter(ir, lines.append).run()
        self.assertEqual(lines, ["16"])
        view = next(record for key, record in ir.records.items() if key.startswith("dyn$"))
        self.assertEqual([ty.name for ty in view.children[1].attrs["type"].args], ["EnvPtr", "i32", "i32"])

    def test_ineligible_trait_rejected_even_without_a_call(self):
        for signature in (
                "fn area(self: Self) -> i32", "fn area(self: mut Self) -> i32",
                "fn area(self: ref Self) -> Self", "fn area(self: ref Self, x: ref Self) -> i32",
                "fn area(self: ref Self) -> i32 using IO", "fn make(comptime T: Type, x: T) -> T",
                "fn area(self: ref Self) -> i32 fn reset(self: mut Self)",
                "fn area(self: ref Self) -> i32 fn write(self: ref Self) using IO",
                "fn area(self: ref Self) -> i32 fn eq(self: ref Self, other: ref Self) -> bool",
                "type Item fn area(self: ref Self) -> Item", ""):
            with self.subTest(signature=signature):
                self.rejected("trait Shape { " + signature + " }\n" + CONSUME + "fn main() {}", "E228")

    def test_inherited_and_unused_methods_obey_all_view_restrictions(self):
        self.rejected("""trait Reset { fn reset(self: mut Self) }
trait Shape: Reset { fn area(self: ref Self) -> i32 }
""" + CONSUME + "fn main() {}", "E228")
        source = """trait Shape {
    fn area(self: ref Self) -> i32
    fn other(self: ref Self) -> i32 { return 7 }
}
type Circle { a: i32 }
impl Shape for Circle { fn area(self: ref Self) -> i32 { return self.a } }
""" + CONSUME + "fn main() { let c = Circle { a: 10 } print(consume(dyn(Shape, ref c))) }"
        lines = []
        Interpreter(self.compile(source), lines.append).run()
        self.assertEqual(lines, ["10"])

    def test_imported_default_and_override_keep_declaring_trait_and_error(self):
        library = """pub error Missing { Empty }
pub trait Value { fn value(self: ref Self) -> Missing!i32 { return 12 } }
pub type Plain { n: i32 }
pub type Custom { n: i32 }
impl Value for Plain {}
impl Value for Custom {
    fn value(self: ref Self) -> Missing!i32 { fail Missing.Empty }
}
"""
        ir = self.compile("""import lib.{Missing, Value, Plain, Custom}
fn read(v: ref dyn Value) -> Missing!i32 { return Value.value(v) }
fn main() {
    let a = Plain { n: 1 }
    let b = Custom { n: 2 }
    print(read(dyn(Value, ref a)) catch -1, read(dyn(Value, ref b)) catch -1)
}
""", library)
        lines = []
        Interpreter(ir, lines.append).run()
        self.assertEqual(lines, ["12 -1"])

    def test_error_slots_preserve_source_checks(self):
        prefix = """error Missing { Empty }
type Item { n: i32 }
trait Value { fn value(self: ref Self) -> Missing!i32 { return 7 } }
"""
        self.rejected(prefix + "fn read(v: ref dyn Value) { Value.value(v) } fn main() {}", "E151")
        self.rejected(prefix + "fn read(v: ref dyn Value) {} fn main() { let x = Item { n: 1 } "
                      "read(dyn(Value, ref x)) }", "E223")
        self.rejected(prefix + "fn bad(f: fn(i32) -> Missing!i32) {} fn main() {}", "E711")
        self.rejected("""error Missing { Empty }
type Item { private n: i32 }
trait Value { fn value(self: ref Self) -> Missing!Missing!Item }
fn read(v: ref dyn Value) {}
fn main() {}
""", "E228")

    def test_nested_dispatch_result_verifies_every_leaf(self):
        from crank_lang.ir.ir_verify import IRInvariantError
        from crank_lang.ir.pass_verify import concrete_calls, verification

        path = Path(__file__).parent / "pass" / "dyn-nested-result.crk"
        with verification("native"):
            ir = self.compile(path.read_text())
            ir.records["Mark"].children[0].attrs["private"] = True
            with self.assertRaisesRegex(IRInvariantError, "invalid indirect copy type"):
                concrete_calls(ir, "replay")

    def test_record_results_require_independent_plain_storage(self):
        for decl in ("type Item { private x: i32 }", "type Item { x: []u8 }",
                     "type Item { x: Buffer(u8) }", "type Inner { private x: i32 } type Item { x: Inner }",
                     "type Inner { x: []i32 } type Item { x: Inner }",
                     "type Inner { x: Buffer(u8) } type Item { x: Inner }",
                     "type Inner {} type Item { x: Inner }",
                     "type Inner(comptime T: Type) { private x: T } type Item { x: Inner(i32) }",
                     "type Item { x: Host }", "type Item { x: Id(i32) }", "distinct type Item = i32",
                     "type Item {}", 'import "base:cleanup"\ntype Item { x: i32 } '
                     "impl cleanup.Cleanup for Item { fn cleanup(self: mut Self) { print(self.x) } }"):
            with self.subTest(decl=decl):
                self.rejected(decl + " error Bad { Empty } trait Read { fn read(self: ref Self) -> Bad!Item } "
                              "fn get(s: ref dyn Read) {} fn main() {}", "E228")

    def test_record_result_reserves_one_wasm_parameter(self):
        def source(n):
            args = ", ".join(f"x{i}: i32" for i in range(n))
            return ("type Item { value: i32 } trait Read { fn read(self: ref Self, " + args +
                    ") -> Item } fn get(s: ref dyn Read) {} fn main() {}")
        self.compile(source(998))
        self.rejected(source(999), "E228")

    def test_imported_aligned_record_result_uses_return_type_identity(self):
        library = """pub type Item { align(32) value: i64, valid: bool }
pub type Meter { n: i64 }
pub trait Read { fn read(self: ref Self) -> Item }
impl Read for Meter {
    fn read(self: ref Self) -> Item { return Item { value: self.n, valid: true } }
}"""
        ir = self.compile("""import lib.{Read, Meter, Item}
fn get(s: ref dyn Read) -> Item { return Read.read(s) }
fn main() {
    let meter = Meter { n: 9 }
    let item = get(dyn(Read, ref meter))
    print(item.value, item.valid)
}""", library)
        lines = []
        Interpreter(ir, lines.append).run()
        self.assertEqual(lines, ["9 true"])

    def test_method_qualification_and_table_privacy(self):
        base = "trait Shape { fn area(self: ref Self) -> i32 fn radius(self: ref Self) -> i32 }\n"
        for code, body in (("E228", "return Foreign.area(s)"), ("E171", "print(s.table) return 1"),
                           ("E171", "let leaked = s return Shape.area(leaked)")):
            with self.subTest(body=body):
                self.rejected(base + "trait Foreign { fn area(self: ref Self) -> i32 }\n"
                              + "fn use(s: ref dyn Shape) -> i32 { " + body + " }\nfn main() {}", code)

    def test_loan_cannot_escape_or_expose_its_representation(self):
        for body in ("let x = s", "print(s.env)", "print(s.code)", "print(s)", "return s",
                     "let a = apply(fn [copy s]() { return Shape.area(s) })"):
            with self.subTest(body=body):
                self.rejected(TRAIT + "fn apply(f: ref fn() -> i32) -> i32 { return f() }\n"
                              + "fn use(s: ref dyn Shape) -> i32 { " + body + "\nreturn 0 }\nfn main() {}", "E171")

    def test_only_explicit_named_shared_arguments(self):
        pre = TRAIT + CONSUME + "type Square { x: i32 }\ntrait Other {}\n"
        for code, expr in (("E228", "consume(c)"), ("E228", "consume(dyn(Other, ref c))"),
                           ("E171", "consume(dyn(Shape, mut c))"), ("E171", "consume(dyn(Shape, c))"),
                           ("E171", "dyn(Shape, ref c)"), ("E223", "consume(dyn(Shape, ref x))")):
            with self.subTest(expr=expr):
                self.rejected(pre + "fn main() { mut c = Circle { a: 2 }\nlet x = Square { x: 1 }\n"
                              + "let result = " + expr + " }", code)

    def test_shared_constructor_rejects_expressions_even_when_folded(self):
        source = TRAIT + "fn use(n: i32, s: ref dyn Shape) { print(n, Shape.area(s)) }\n"
        for expression in ("~-1", "1 + 2", "c.a"):
            with self.subTest(expression=expression):
                self.rejected(source + "fn main() { let c = Circle { a: 2 } use(" + expression
                              + ", dyn(Shape, ref c)) }", "E171")

    def test_shared_constructor_checks_callback_captures(self):
        prefix = TRAIT + """fn one() -> i32 { return 1 }
fn apply(f: ref fn() -> i32, s: ref dyn Shape) { print(f() + Shape.area(s)) }
fn main() { let c = Circle { a: 2 } apply("""
        suffix = ", dyn(Shape, ref c)) }"
        for callback in ("one", "fn () { return 1 }", "fn [ref c]() { return c.a - 1 }"):
            with self.subTest(callback=callback):
                lines = []
                Interpreter(self.compile(prefix + callback + suffix), lines.append).run()
                self.assertEqual(lines, ["3"])
        self.rejected(prefix.replace("let c", "mut c") + "fn [mut c]() { c.a += 1 return c.a }" + suffix, "E171")

    def test_shared_constructor_rechecks_forwarded_captures(self):
        prefix = TRAIT + """fn apply(f: ref fn() -> i32, s: ref dyn Shape) { print(f() + Shape.area(s)) }
fn relay(c: Circle, f: ref fn() -> i32) { apply(f, dyn(Shape, ref c)) }
"""
        self.rejected(prefix + """fn main() {
    mut n: i32 = 1
    relay(Circle { a: 2 }, fn [mut n]() { n += 1 return n })
}
""", "E171")
        self.rejected(prefix + """fn unused(c: Circle, f: ref fn() -> i32) {
    mut n: i32 = 1
    apply(fn [mut n]() { n += 1 return n }, dyn(Shape, ref c))
}
fn main() {}
""", "E171")

    def test_loan_cannot_overlap_writes_or_be_sent_to_tasks(self):
        self.rejected(TRAIT + """fn use(s: ref dyn Shape, x: mut Circle) { x.a += Shape.area(s) }
fn main() { mut c = Circle { a: 2 }
    use(dyn(Shape, ref c), mut c)
}
""", "E171")
        self.rejected(TRAIT + CONSUME + """fn run() -> task.Error!void {
    let c = Circle { a: 2 }
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let handle = try spawn tasks, consume(dyn(Shape, ref c))
        print(try task.join(move handle))
    }
}
fn main() {}
""", "E171")

    def test_imported_view_uses_its_declaring_trait(self):
        library = TRAIT.replace("trait Shape", "pub trait Shape").replace("type Circle", "pub type Circle")
        library += "pub " + CONSUME + "pub fn helper(c: ref Circle) -> i32 { return consume(dyn(Shape, ref c)) }\n"
        ir = self.compile("""import lib.{Shape, Circle, consume, helper}
fn forward(s: ref dyn Shape) -> i32 { return consume(s) }
fn main() {
    let c = Circle { a: 12 }
    print(forward(dyn(Shape, ref c)), helper(c))
}
""", library)
        lines = []
        Interpreter(ir, lines.append).run()
        self.assertEqual(lines, ["12 12"])

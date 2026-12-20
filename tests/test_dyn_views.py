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
type Item { n: i32 }
trait Value { fn value(self: ref Self) -> Missing!Missing!Item }
fn read(v: ref dyn Value) {}
fn main() {}
""", "E228")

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

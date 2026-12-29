"""Argument-mode errors identify the parameter and the source argument."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.modules import compile_path


class ArgumentModeHintTests(unittest.TestCase):
    def diagnostics(self, source):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(source)
            return compile_path(path)[2]

    def test_trait_arity_counts_written_arguments_and_names_the_method(self):
        source = """trait Add {
    fn add(self: ref Self, amount: i32) -> i32
    fn other(self: ref Self, amount: i32) -> i32 { return Add.add(self, amount) }
}
type Cell(comptime T: Type) { x: T }
impl(comptime T: Type) Add for Cell(T) {
    fn add(self: ref Self, n: i32) -> i32 { return n }
}
"""
        for method, setup, line in (
                ("add", "fn main() { let x = Cell(i32) { x: 1 }", 2),
                ("other", "fn main() { let x = Cell(i32) { x: 1 }", 3),
                ("add", "fn show(comptime T: Type, x: ref T) where T: Add {", 2),
                ("add", "fn show(x: ref dyn Add) {", 2)):
            for args, count in (("x", 1), ("x, 2, 3", 3)):
                with self.subTest(setup=setup, method=method, args=args):
                    body = setup + f" print(Add.{method}({args})) }}"
                    issue, = self.diagnostics(source + body)
                    self.assertEqual(issue.code, "E108")
                    self.assertEqual(issue.message, f"Add.{method} expects 2 arguments, found {count}")
                    self.assertEqual(issue.notes[0][1].line, line)
                    self.assertIn("self, amount", issue.notes[0][0])
                    self.assertEqual([t.text for _, t in issue.notes[1:]], ["3"] if count == 3 else [])

    def test_trait_call_preserves_a_receiver_error(self):
        source = """trait Add { fn add(self: ref Self, amount: i32) -> i32 }
impl Add for i32 { fn add(self: ref Self, amount: i32) -> i32 { return self + amount } }
fn number(value: i32) -> i32 { return value }
fn main() { print(Add.add(number())) }
"""
        issue, = self.diagnostics(source)
        self.assertEqual(issue.message, "number expects 1 argument, found 0")
        self.assertEqual(issue.notes[0][1].line, 3)

    def test_associated_function_keeps_the_explicit_type_operand(self):
        source = """trait Create { fn create(seed: i32) -> i32 { return seed } }
impl Create for i32 {}
fn main() { print(Create.create(i32, 1, 2)) }
"""
        issue, = self.diagnostics(source)
        self.assertEqual(issue.message, "Create.create expects 2 arguments, found 3")
        self.assertIn("Self, seed", issue.notes[0][0])
        self.assertEqual(issue.notes[1][1].text, "2")
        self.assertFalse(self.diagnostics(source.replace("i32, 1, 2", "i32, 1")))

    def test_positioned_read(self):
        source = """import "core:fs"
fn main(system: Host) -> fs.Error!void {
    mut right = try fs.open_path(system.anywhere, "right")
    defer fs.discard(move right)
    mut b = [1]u8 { 0 }
    let count = try fs.read_at(ARGS)
    print(count)
}
"""
        for args, index, name in (("ref right, 0, mut b", 1, "file"),
                                  ("mut right, 0, mut b", 2, "into")):
            with self.subTest(args=args):
                diagnostic, = self.diagnostics(source.replace("ARGS", args))
                self.assertEqual(diagnostic.code, "E111")
                self.assertEqual(diagnostic.message, f"Parameter {name} requires an explicit mut argument")
                self.assertIn(f"Argument {index} corresponds to parameter {name}.", diagnostic.hint)
                self.assertIn("with mut", diagnostic.hint)
        self.assertFalse(self.diagnostics(source.replace("ARGS", "mut right, mut b, 0")))

    def test_readonly_parameter(self):
        source = "fn show(item: ref i32) { print(item) } fn main() { mut x = 1 show(mut x) }"
        diagnostic, = self.diagnostics(source)
        self.assertEqual(diagnostic.code, "E111")
        self.assertIn("Use ref", diagnostic.hint)
        self.assertFalse(self.diagnostics(source.replace("show(mut x)", "show(ref x)")))

    def test_inference_visits_second_argument_first(self):
        source = """fn set(comptime T: Type, value: T, target: mut T) { target = value }
fn main() { mut x = 1 set(2, x) }
"""
        diagnostic, = self.diagnostics(source)
        self.assertEqual(diagnostic.code, "E111")
        self.assertIn("Argument 2 corresponds to parameter target.", diagnostic.hint)
        self.assertFalse(self.diagnostics(source.replace("set(2, x)", "set(2, mut x)")))

    def test_value_parameter_does_not_suggest_a_borrow(self):
        source = "fn show(item: i32) { print(item) } fn main() { mut x = 1 show(mut x) }"
        diagnostic, = self.diagnostics(source)
        self.assertEqual(diagnostic.code, "E111")
        self.assertIn("Remove mut", diagnostic.hint)
        self.assertFalse(self.diagnostics(source.replace("show(mut x)", "show(x)")))

    def test_ref_fn_specialization_preserves_source_position(self):
        source = """fn id(value: i32) -> i32 { return value }
fn apply(f: ref fn(i32) -> i32, out: mut i32) { out = f(1) }
fn main() { mut x = 1 apply(id, x) }
"""
        diagnostic, = self.diagnostics(source)
        self.assertEqual(diagnostic.code, "E111")
        self.assertIn("Argument 2 corresponds to parameter out.", diagnostic.hint)
        self.assertFalse(self.diagnostics(source.replace("apply(id, x)", "apply(id, mut x)")))

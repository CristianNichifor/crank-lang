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

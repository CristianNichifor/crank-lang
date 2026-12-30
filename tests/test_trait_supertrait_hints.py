"""Direct dispatch must explain which bound prevents the required impl."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.modules import compile_path


SOURCE = """trait Key {}
trait Parent {}
trait Middle: Parent {}
trait Child: Middle { fn read(self: ref Self) -> i32 }
type Box(comptime T: Type) { value: T }
impl Key for i32 {}
impl(comptime T: Type) Parent for Box(T) where T: Key {}
impl(comptime T: Type) Middle for Box(T) {}
impl(comptime T: Type) Child for Box(T) {
    fn read(self: ref Self) -> i32 { return 7 }
}
fn main() { let v = Box(u8) { value: 3 } print(Child.read(v)) }
"""


class SupertraitHints(unittest.TestCase):
    def test_direct_call_explains_transitive_requirement(self):
        [issue] = compile_source(SOURCE)[-1]
        self.assertEqual(issue.code, "E223")
        self.assertIn("Child.read requires Box(u8)", issue.hint)
        self.assertIn("a supertrait of Middle", issue.hint)
        self.assertIn("Box(T) requires T: Key", issue.hint)
        self.assertIn("u8 does not implement Key", issue.hint)
        self.assertEqual([token.line for _, token in issue.notes], [2, 7])

    def test_direct_call_explains_immediate_requirement(self):
        source = SOURCE.replace("Child: Middle", "Child: Parent")
        [issue] = compile_source(source)[-1]
        self.assertEqual(issue.code, "E223")
        self.assertIn("supertrait Parent", issue.hint)
        self.assertIn("Box(T) requires T: Key", issue.hint)
        self.assertNotIn("Middle", issue.hint)

    def test_imported_traits_point_to_their_original_module(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            library = entry.with_name("traits.crk")
            definitions, main = SOURCE.split("fn main()")
            library.write_text("module traits\n" + definitions.replace("trait ", "pub trait ").replace(
                "type Box", "pub type Box"))
            entry.write_text("module main\nimport traits.{Box, Child}\nfn main()" + main)
            [issue] = compile_path(entry)[2]
            self.assertEqual(issue.code, "E223")
            self.assertIn("Box(T) requires T: Key", issue.hint)
            self.assertNotRegex(issue.hint, r"m\d+__")
            self.assertEqual([Path(token.file) for _, token in issue.notes], [library.resolve()] * 2)

    def test_satisfying_the_inner_bound_allows_both_calls(self):
        for parent in ("Middle", "Parent"):
            with self.subTest(parent=parent):
                source = SOURCE.replace("Child: Middle", "Child: " + parent)
                self.assertEqual(compile_source(source.replace("Box(u8)", "Box(i32)"))[-1], [])

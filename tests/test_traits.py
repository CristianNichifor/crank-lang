"""Static traits: impl calls lower to direct calls before any backend runs."""
from pathlib import Path
import tempfile
import unittest

from frontend import Fault
from ir import lower
from modules import compile_path
from runtime import Interpreter

HEAD = """trait Eq { fn eq(self: ref Self, other: ref Self) -> bool }
type Id { raw: u32 }
impl Eq for Id { fn eq(self: ref Id, other: ref Id) -> bool { return self.raw == other.raw } }
impl Eq for i32 { fn eq(self: ref i32, other: ref i32) -> bool { return self == other } }
fn same(comptime T: Type, a: ref T, b: ref T) -> bool where T: Eq { return a.eq(b) }
"""


def compile_source(source, extra=None):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.uni"
        path.write_text(source)
        for name, text in (extra or {}).items(): (Path(folder) / name).write_text(text)
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            d = diagnostics[0]
            raise Fault(d.code, d.message, d.token, d.hint)
        return lower(checker)


def calls(node, found):
    if node.kind == "call": found.add(node.attrs.get("callee"))
    for child in node.children: calls(child, found)
    for key in ("body", "else", "arms"):
        for child in node.attrs.get(key, []): calls(child, found)
    return found


def run_main(ir):
    lines = []
    Interpreter(ir, lines.append).run()
    return lines


class StaticTraitTests(unittest.TestCase):
    def test_calls_become_direct_calls_to_impl_functions(self):
        ir = compile_source(HEAD + """fn main() {
    let a = Id { raw: 1 }
    let n: i32 = 4
    print(a.eq(a))
    print(same(Id, a, a))
    print(same(i32, n, 5))
}
""")
        self.assertIn("Eq__Id__eq", ir.functions)
        self.assertIn("Eq__i32__eq", ir.functions)
        self.assertNotIn("Eq__eq", ir.functions)
        found = set()
        for fn in ir.functions.values(): calls(fn, found)
        self.assertLessEqual({"Eq__Id__eq", "Eq__i32__eq"}, found)
        self.assertNotIn("Eq__eq", found)
        self.assertNotIn("eq", found)
        self.assertEqual(run_main(ir), ["true", "true", "false"])

    def test_impls_work_inside_an_imported_module(self):
        library = ("module ids\n" + HEAD + "export fn equal_ids(a: u32, b: u32) -> bool {\n"
                   "    let x = Id { raw: a }\n    let y = Id { raw: b }\n"
                   "    return same(Id, x, y) == x.eq(y) and Eq.eq(x, y)\n}\n")
        ir = compile_source("module main\nimport ids.{equal_ids}\nfn main() { print(equal_ids(3, 3)) }\n",
                            {"ids.uni": library})
        self.assertEqual(run_main(ir), ["true"])

    def test_diagnostics(self):
        cases = {
            "E220": "impl Missing for i32 { }\nfn main() {}\n",
            "E223": HEAD + "fn main() { let x: u8 = 1\n print(same(u8, x, x)) }\n",
            "E225": HEAD + "fn less(comptime T: Type, a: T, b: T) -> bool where T: Eq { return a < b }\nfn main() {}\n",
            "E226": HEAD + "impl Eq for Id { fn eq(self: ref Id, other: ref Id) -> bool { return true } }\nfn main() {}\n",
        }
        for code, source in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(Fault) as raised: compile_source(source)
                self.assertEqual(raised.exception.diagnostic.code, code)


if __name__ == "__main__":
    unittest.main()

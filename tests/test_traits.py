"""Static traits: impl calls lower to direct calls before any backend runs."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from frontend import Fault
from ir import lower
from modules import compile_path
from runtime import Interpreter

HEAD = """trait Eq { fn eq(self: ref Self, other: ref Self) -> bool }
type Ident { raw: u32 }
impl Eq for Ident { fn eq(self: ref Ident, other: ref Ident) -> bool { return self.raw == other.raw } }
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
    let a = Ident { raw: 1 }
    let n: i32 = 4
    print(a.eq(a))
    print(same(Ident, a, a))
    print(same(i32, n, 5))
}
""")
        self.assertIn("Eq__Ident__eq", ir.functions)
        self.assertIn("Eq__i32__eq", ir.functions)
        self.assertNotIn("Eq__eq", ir.functions)
        found = set()
        for fn in ir.functions.values(): calls(fn, found)
        self.assertLessEqual({"Eq__Ident__eq", "Eq__i32__eq"}, found)
        self.assertNotIn("Eq__eq", found)
        self.assertNotIn("eq", found)
        self.assertEqual(run_main(ir), ["true", "true", "false"])

    def test_impls_work_inside_an_imported_module(self):
        library = ("module ids\n" + HEAD + "export fn equal_ids(a: u32, b: u32) -> bool {\n"
                   "    let x = Ident { raw: a }\n    let y = Ident { raw: b }\n"
                   "    return same(Ident, x, y) == x.eq(y) and Eq.eq(x, y)\n}\n")
        ir = compile_source("module main\nimport ids.{equal_ids}\nfn main() { print(equal_ids(3, 3)) }\n",
                            {"ids.uni": library})
        self.assertEqual(run_main(ir), ["true"])

    def test_diagnostics(self):
        cases = {
            "E220": "impl Missing for i32 { }\nfn main() {}\n",
            "E223": HEAD + "fn main() { let x: u8 = 1\n print(same(u8, x, x)) }\n",
            "E225": HEAD + "fn less(comptime T: Type, a: T, b: T) -> bool where T: Eq { return a < b }\nfn main() {}\n",
            "E226": HEAD + "impl Eq for Ident { fn eq(self: ref Ident, other: ref Ident) -> bool { return true } }\nfn main() {}\n",
        }
        for code, source in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(Fault) as raised: compile_source(source)
                self.assertEqual(raised.exception.diagnostic.code, code)


LIB = """module shapes
export trait Eq { fn eq(self: ref Self, other: ref Self) -> bool }
export type Tag { raw: u8 }
impl Eq for i32 { fn eq(self: ref i32, other: ref i32) -> bool { return self == other } }
impl Eq for Tag { fn eq(self: ref Tag, other: ref Tag) -> bool { return self.raw == other.raw } }
export fn same(comptime T: Type, a: ref T, b: ref T) -> bool where T: Eq { return a.eq(b) }
"""
MAIN = "module main\nimport shapes.{Eq,Tag,same}\ntype Ident { raw: u32 }\n"
ID_IMPL = "impl Eq for Ident { fn eq(self: ref Ident, other: ref Ident) -> bool { return self.raw == other.raw } }\n"


class CrossModuleTraitTests(unittest.TestCase):
    def fault(self, source, extra):
        with self.assertRaises(Fault) as raised: compile_source(source, extra)
        return raised.exception.diagnostic.code

    def test_imported_trait_is_implemented_and_called_across_modules(self):
        ir = compile_source(MAIN + ID_IMPL + """fn main() {
    let a = Ident { raw: 1 }
    let b = Ident { raw: 2 }
    let n: i32 = 4
    let t = Tag { raw: 7 }
    print(a.eq(b))
    print(Eq.eq(a, a))
    print(same(Ident, a, a))
    print(same(i32, n, n))
    print(t.eq(t))
}
""", {"shapes.uni": LIB})
        self.assertEqual(run_main(ir), ["false", "true", "true", "true", "true"])
        found = set()
        for fn in ir.functions.values(): calls(fn, found)
        self.assertIn("Eq__Ident__eq", found)
        self.assertFalse([name for name in ir.functions if name.endswith("Eq__eq")])

    def test_traits_resolve_by_declaration_not_spelling(self):
        other = ("module other\ntrait Eq { fn eq(self: ref Self) -> i32 }\n"
                 "impl Eq for i32 { fn eq(self: ref i32) -> i32 { return 9 } }\n"
                 "export fn nine(n: i32) -> i32 { return n.eq() }\n")
        ir = compile_source("module main\nimport shapes.{Eq,same}\nimport other.{nine}\n"
                            "fn main() { let n: i32 = 4\n print(same(i32, n, n))\n print(n.eq(n))\n print(nine(n)) }\n",
                            {"shapes.uni": LIB, "other.uni": other})
        self.assertEqual(run_main(ir), ["true", "true", "9"])

    def test_method_needs_its_trait_in_scope(self):
        with self.assertRaises(Fault):
            compile_source("module main\nimport shapes.{Tag}\nfn main() { let t = Tag { raw: 1 }\n print(t.eq(t)) }\n",
                           {"shapes.uni": LIB})

    def test_cross_module_diagnostics(self):
        extra = {"shapes.uni": LIB}
        cases = {
            "E204": "module main\nimport shapes.{Hidden}\nfn main() {}\n",
            "E220": "module main\nimport shapes.{Tag}\ntype Ident { raw: u32 }\n" + ID_IMPL + "fn main() {}\n",
            "E221": MAIN + "impl Eq for Ident { fn eq(self: ref Ident, other: ref Tag) -> bool { return true } }\nfn main() {}\n",
            "E222": MAIN + "impl Eq for Ident { }\nfn main() {}\n",
            "E223": MAIN + "fn main() { let a = Ident { raw: 1 }\n print(same(Ident, a, a)) }\n",
            "E226": MAIN + ID_IMPL + ID_IMPL + "fn main() {}\n",
        }
        for code, source in cases.items():
            with self.subTest(code=code): self.assertEqual(self.fault(source, extra), code)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_cross_module_fixture_agrees_on_four_backends(self):
        import fuzz_differential as fuzz
        root = Path(__file__).resolve().parent / "pass"
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "support").mkdir()
            shutil.copy(root / "support" / "trait_shapes.uni", Path(folder) / "support")
            results = fuzz.execute((root / "traits-modules.uni").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"} & set(results))
        self.assertEqual(len(results), 4)
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(),
                         ["false", "true", "true", "false", "true", "false", "true", "93", "16", "-1", "16"])

    def test_orphan_impls_are_rejected(self):
        extra = {"shapes.uni": LIB}
        body = "{ fn eq(self: ref Self, other: ref Self) -> bool { return true } }\nfn main() {}\n"
        for head in ("u8", "Tag"):
            with self.subTest(head=head):
                self.assertEqual(self.fault(f"module main\nimport shapes.{{Eq,Tag}}\nimpl Eq for {head} " + body, extra), "E227")


if __name__ == "__main__":
    unittest.main()

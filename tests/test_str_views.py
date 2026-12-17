"""A view of any str is static. That holds because every str is a literal, which these tests guard."""
from pathlib import Path
import re
import unittest

from crank_lang.frontend.frontend import STRING, compile_source
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parent.parent

# Every way to a value from outside the program, or from bytes computed in it, with the refusal for a str.
REFUSED = {
    "C import result": ('extern "C" fn f() -> str;', "", "E210"),
    "C import parameter": ('extern "C" fn f(s: str) -> i32;', "", "E210"),
    "C import record": ('type R { s: str }\nextern "C" fn f(r: R) -> i32;', "", "E210"),
    "C record field": ('extern "C" type R { s: str }', "", "E213"),
    "C callback parameter": ('extern "C" fn f(s: str) { print(s) }', "", "E215"),
    "C export parameter": ('export extern "C" fn f(s: str) -> i32 { return 1 }', "", "E325"),
    "C export slice": ('export extern "C" fn f(s: []str) -> i32 { return 1 }', "", "E325"),
    "C export result": ('export extern "C" fn f() -> str { return "a" }', "", "E325"),
    "C export fallible result": ('error E { A }\nexport extern "C" fn f() -> E!str { return "a" }', "", "E325"),
    "pointer type": ("fn f(p: Ptr(str)) {}", "", "E370"),
    "pointer to a str": ('import "base:ptr"', 'let s = "a" unsafe { let p = ptr.of(ref s) }', "E370"),
    "pointer from an address": ('import "base:ptr"', "unsafe { let p = ptr.from_address(str, 16) }", "E370"),
    "pointer to a record": ('import "base:ptr"\ntype R { s: str }', "unsafe { let p = ptr.from_address(R, 16) }", "E370"),
    "cast from a number": ("", "let s = 1 as str", "E103"),
    "cast from bytes": ("", "let a = [1]u8 { 1 } let s = view(a) as str", "E103"),
    "bytes as a str": ("fn f(a: []u8) -> str { return a }", "", "E103"),
    "bytes for a generic type": ("fn f(comptime T: Type, value: T) -> T { return value }", "let a = [1]u8 { 1 } let s = f(str, view(a))", "E103"),
    "concatenation": ("", 'let s = "a" + "b"', "E103"),
    "constant concatenation": ('const A: str = "a"\nconst B: str = A + "b"', "", "E705"),
    "range": ("", 'let a = "abc" let s = a[0..1]', "E103"),
    "element": ("", 'mut s = "abc" s[0] = 1', "E103"),
    "length": ("", 'mut s = "abc" s.len = 9', "E110"),
    "load": ("", "let a = [16]u8 { repeat 0 } let s = load_little_endian(str, a, 0)", "E380"),
}

# The expressions that have the type str. None makes one: they name, read or hand on a value that exists.
CARRIERS = {"literal", "name", "member", "index", "deref", "call", "prefix", "binary", "enum_take", "enum_borrow"}


class StrIsALiteralTests(unittest.TestCase):
    def test_no_other_source_of_a_str(self):
        for name, (declarations, body, code) in REFUSED.items():
            with self.subTest(name):
                codes = [d.code for d in compile_source(f"{declarations}\nfn main() {{ {body} }}\n")[3]]
                self.assertIn(code, codes)

    def test_the_runtime_makes_a_str_only_of_a_literal(self):
        sources = [*(ROOT / "runtime/c").glob("*.[ch]"), *(ROOT / "crank_lang/backends").rglob("*.py")]
        values = [(path.name, value) for path in sources for value in re.findall(r"\(uni_str\)\{+(.{3})", path.read_text())]
        self.assertGreater(len(values), 10)
        for path, value in values:
            self.assertTrue(value[0] in '"0' or value == "c_s", (path, value))  # c_string(...) of the emitter

    def test_expressions_of_type_str_carry_one(self):
        kinds, calls = set(), set()
        for path in sorted((ROOT / "tests/pass").glob("*.crk")):
            if "str" not in path.read_text(): continue
            ir = checked(path)
            for fn in [*ir.functions.values(), *ir.tests]: self.collect(ir, fn, kinds, calls)
        self.assertGreater(len(kinds), 5)
        self.assertLessEqual(kinds, CARRIERS)
        self.assertEqual(calls, set())

    def collect(self, ir, root, kinds, calls):
        """The kinds of the str expressions below root, and the callees that are no function of the program."""
        pending = [root]
        while pending:
            node = pending.pop()
            if isinstance(node, dict): pending += node.values(); continue
            if isinstance(node, (list, tuple)): pending += node; continue
            if not hasattr(node, "children"): continue
            pending += node.children
            pending += [value for key, value in node.attrs.items() if isinstance(value, (list, tuple, dict)) or hasattr(value, "children")]
            if node.kind in {"fn", "param", "bind", "assign"} or node.attrs.get("resolved") != STRING: continue
            kinds.add(node.kind)
            if node.kind == "call" and not node.attrs.get("indirect"):
                name = ir.call_parts(node)[0]
                if name not in ir.functions: calls.add(name)


if __name__ == "__main__":
    unittest.main()

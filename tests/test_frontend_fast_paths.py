"""Frontend fast paths keep the diagnostics and graphs of their general forms."""
import copy
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Node, Parser, Token, Ty, compile_source


def codes(source):
    """The primary diagnostic; later ones may cascade from it."""
    return [d.code for d in compile_source(source)[3]][:1]


class LiteralRangeTests(unittest.TestCase):
    def test_integer_literal_bounds_match_type_widths(self):
        for name in ("i32", "i64", "u8", "u32", "u64", "usize"):
            bits = 64 if name == "usize" else int(name[1:])
            signed = name.startswith("i")
            low = -(1 << (bits - 1)) if signed else 0
            high = (1 << (bits - 1 if signed else bits)) - 1
            for value, accepted in ((low, True), (high, True), (low - 1, False), (high + 1, False)):
                with self.subTest(name=name, value=value):
                    source = f"fn main() {{ let x: {name} = {value}\n print(x) }}"
                    diagnostics = compile_source(source)[3]
                    if accepted:
                        self.assertEqual(diagnostics, [])
                    else:
                        self.assertEqual(diagnostics[0].code, "E103")
                        self.assertIn(f"outside the range of {name}", diagnostics[0].message)

    def test_number_spellings_parse_as_before(self):
        for text, expected in (("7", 7), ("7.5", 7.5), ("7e2", 700.0), ("7E2", 700.0), ("7.5e-1", 0.75)):
            with self.subTest(text=text):
                node = Parser(text).expr()
                self.assertEqual((node.kind, type(node.value), node.value),
                                 ("literal", type(expected), expected))


class MembershipDiagnosticTests(unittest.TestCase):
    def test_comptime_shadowing_and_type_names_are_rejected(self):
        generic = "fn f(comptime T: Type, comptime N: usize, x: T) -> T {{ {body} return x }}\nfn main() {{}}"
        self.assertEqual(codes(generic.format(body="let T = 1")), ["E180"])
        self.assertEqual(codes(generic.format(body="let N = 1")), ["E180"])
        self.assertEqual(codes(generic.format(body="for N in [1]i32 {1} {}")), ["E180"])
        self.assertEqual(codes("type P { x: i32 }\nfn main() { let y = P\n print(y) }"), ["E130"])
        self.assertEqual(codes("fn main() { let y = i32\n print(y) }"), ["E130"])

    def test_numeric_operator_checks_accept_generic_and_reject_other_operands(self):
        self.assertEqual(codes("fn f(comptime T: Type, x: T) -> T { mut y = x\n y += x\n return -y }\nfn main() {}"), [])
        self.assertEqual(codes('fn main() { mut s = "a"\n s += "b" }'), ["E103"])
        self.assertEqual(codes('fn main() { let b = -true }'), ["E103"])
        self.assertEqual(codes('fn main() { let b = 1.5 < 2.5\n let c = [2]i32 {1, 2}\n print(c[1.0]) }'), ["E103"])


class AstCopyFastPathTests(unittest.TestCase):
    def graph(self):
        token = Token("id", "value", 0, 5, 1, 1, "source.crk")
        shared_list = [1, "two"]
        shared_dict = {"items": shared_list}
        leaf = Node("name", token, "value", attrs={"resolved": Ty("i32"), "meta": shared_dict})
        tupled = (leaf, token, Ty("u8"))
        root = Node("root", token, children=[leaf, leaf],
                    attrs={"alias": shared_list, "meta": shared_dict, "tupled": tupled,
                           3: "int key", ("pair", 1): leaf, "self": None})
        root.attrs["self"] = root
        return root

    def check_aliases(self, original, cloned):
        self.assertIsNot(cloned, original)
        self.assertIs(cloned.children[0], cloned.children[1])
        self.assertIs(cloned.attrs["alias"], cloned.attrs["meta"]["items"])
        self.assertIs(cloned.attrs["meta"], cloned.children[0].attrs["meta"])
        self.assertIs(cloned.attrs["tupled"][0], cloned.children[0])
        self.assertIs(cloned.attrs["tupled"][1], cloned.token)
        self.assertIs(cloned.attrs[("pair", 1)], cloned.children[0])
        self.assertIs(cloned.attrs["self"], cloned)
        self.assertIs(cloned.token, cloned.children[0].token)
        self.assertIsNot(cloned.token, original.token)
        self.assertIsNot(cloned.attrs["alias"], original.attrs["alias"])
        self.assertIs(cloned.children[0].attrs["resolved"], original.children[0].attrs["resolved"])
        self.assertEqual(list(cloned.attrs), list(original.attrs))

    def test_inlined_copy_matches_standard_deepcopy_aliasing(self):
        original = self.graph()
        self.check_aliases(original, copy.deepcopy(original))
        with patch.object(Node, "__deepcopy__", None), patch.object(Token, "__deepcopy__", None):
            reference = copy.deepcopy(original)
        self.check_aliases(original, reference)
        cloned = copy.deepcopy(original)
        self.assertEqual(cloned.attrs["alias"], reference.attrs["alias"])
        cloned.attrs["alias"].append(3)
        self.assertEqual(original.attrs["alias"], [1, "two"])

    def test_shared_memo_respects_preseeded_entries(self):
        original = self.graph()
        replacement = ["preseeded"]
        cloned = copy.deepcopy(original, {id(original.attrs["alias"]): replacement})
        self.assertIs(cloned.attrs["alias"], replacement)
        self.assertIs(cloned.attrs["meta"]["items"], replacement)

    def test_conservative_atomic_mode_uses_standard_deepcopy(self):
        original = self.graph()
        with patch.object(frontend, "_COPY_ATOMICS_IGNORE_MEMO", False), \
                patch.object(frontend, "_copy_value", side_effect=AssertionError("inlined copy used")):
            self.check_aliases(original, copy.deepcopy(original))


if __name__ == "__main__":
    unittest.main()

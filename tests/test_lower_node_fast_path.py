"""Lowerer.node substitutes ordinary nodes inline: fresh attributes, fewer calls, the same IR."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, Node, Token, Ty, compile_source
from crank_lang.ir import ir as ir_module
from crank_lang.ir.ir import ADDRESS_WORD, Lowerer, _lower_owned_fresh, lower

TOKEN = Token("name", "x", 0, 1, 1, 1, "a295.crk")

PROGRAM = '''
    type Pair { left: i32, right: i32 }
    fn pick(comptime T: Type, first: T, second: T, take_first: bool) -> T {
        if take_first { return first }
        return second
    }
    fn total(items: []i32) -> i32 {
        mut sum = 0
        for item in items { sum += item }
        return sum
    }
    fn main() -> i32 {
        let pair = Pair { left: 3, right: 4 }
        let values = [3]i32 { 1, 2, 3 }
        return pick(i32, pair.left, pair.right, true) + total(view(values))
    }
'''


def lowerer():
    made = Lowerer.__new__(Lowerer)
    made._erase_raw_pointers = True
    made._function_reuse = None
    made._active_source_function = None
    made.token = TOKEN
    return made


def counting(made):
    """Record what reaches subst on this lowerer."""
    seen = []
    def subst(value, mapping):
        seen.append(value)
        return Lowerer.subst(made, value, mapping)
    made.subst = subst
    return seen


def nodes(root):
    pending, seen = [root], set()
    while pending:
        node = pending.pop()
        if type(node) is not Node or id(node) in seen: continue
        seen.add(id(node))
        yield node
        pending.extend(node.children)
        for value in node.attrs.values():
            if type(value) is list: pending.extend(value)
            elif type(value) is dict: pending.extend(value.values())
            else: pending.append(value)


def checked(source=PROGRAM):
    _, _, checker, diagnostics = compile_source(source)
    assert diagnostics == [], [d.message for d in diagnostics]
    return checker


class InlineAttributeTest(unittest.TestCase):
    def test_result_matches_subst_with_fresh_containers(self):
        for mapping in ({}, {"T": Ty("i32")}):
            leaf = Node("name", TOKEN, "leaf")
            attrs = {"resolved": Ty("T"), "type": Ty("u8"), "view": Ty("slice", Ty("T")), "flag": True,
                     "tag": 3, "text": "T", "none": None, "runs": (Ty("T"),), "holder": leaf,
                     "body": [leaf], "fields": {"f": leaf}, "table": {"k": Ty("T")}}
            before = dict(attrs)
            expected = Lowerer.subst(lowerer(), attrs, mapping)
            if mapping: expected["supplied_type"] = True
            node = Node("binary", TOKEN, "+", attrs=attrs)
            made = lowerer()
            made.node(node, mapping)
            self.assertEqual(node.attrs, expected)
            self.assertEqual(list(node.attrs), list(expected))
            self.assertIs(type(node.attrs), dict)
            # The node owns new containers; the dict it had is left as it was.
            self.assertIsNot(node.attrs, attrs)
            self.assertEqual(attrs, before)
            for key in ("body", "fields", "table"):
                self.assertIsNot(node.attrs[key], attrs[key], key)
            self.assertIs(node.attrs["body"][0], leaf)
            self.assertIs(node.attrs["fields"]["f"], leaf)
            self.assertIs(node.attrs["holder"], leaf)

    def test_concrete_atomic_types_are_kept_without_a_call(self):
        made = lowerer()
        seen = counting(made)
        ty, text = Ty("i32"), "name"
        node = Node("name", TOKEN, "x", attrs={"resolved": ty, "callee": text, "mutable": False, "type": None})
        made.node(node, {})
        self.assertEqual(seen, [])
        self.assertIs(node.attrs["resolved"], ty)
        made.node(node, {"Other": Ty("u8")})
        self.assertEqual(seen, [])
        self.assertIs(node.attrs["resolved"], ty)

    def test_single_result_expression_visits_operands_without_nested_lookups(self):
        class Queries:
            count = 0

            def isdisjoint(self, attrs):
                self.count += 1
                return keys.isdisjoint(attrs)

        keys = ir_module._LOWERED_NESTED_KEYS
        queries = Queries()
        number = Node("name", TOKEN, "N", attrs={"resolved": Ty("usize")})
        inner = Node("prefix", TOKEN, "~", [number], {"resolved": Ty("usize")})
        other = Node("name", TOKEN, "x", attrs={"resolved": Ty("usize")})
        attrs = {"resolved": Ty("usize")}
        outer = Node("binary", TOKEN, "+", [inner, other], attrs)
        with patch.object(ir_module, "_LOWERED_NESTED_KEYS", queries):
            lowerer().node(outer, {"N": 7})
        self.assertEqual(queries.count, 0)
        self.assertIsNot(outer.attrs, attrs)
        self.assertEqual((number.kind, number.children[0].value), ("cast", 7))
        self.assertEqual(other.value, "x")

    def test_concrete_deref_still_records_missing_operand_types_for_replay(self):
        from types import SimpleNamespace
        worker = lowerer()
        worker._function_reuse = SimpleNamespace(needs_operand_types=set())
        worker._active_source_function = Node("fn", TOKEN, "read")
        child = Node("name", TOKEN, "place")
        worker.node(Node("deref", TOKEN, children=[child], attrs={"resolved": Ty("u8")}), {})
        self.assertEqual(worker._function_reuse.needs_operand_types, {"read"})

    def test_types_that_can_change_still_reach_subst(self):
        made = lowerer()
        seen = counting(made)
        view, pointer, parameter = Ty("slice", Ty("u8")), Ty("Ptr", Ty("u8")), Ty("T")
        bare, sized = Ty("MutPtr"), Ty("i64", None, "task.Cancel")
        node = Node("name", TOKEN, "x", attrs={"a": view, "b": pointer, "c": parameter, "d": bare, "e": sized})
        made.node(node, {"T": Ty("u16")})
        reached = {id(value) for value in seen}
        for value in (view, pointer, parameter, bare, sized):
            self.assertIn(id(value), reached, value)
        self.assertEqual(node.attrs, {"a": view, "b": ADDRESS_WORD, "c": Ty("u16"), "d": ADDRESS_WORD, "e": sized})

    def test_raw_pointer_names_are_kept_beside_c_declarations(self):
        made = lowerer()
        made._erase_raw_pointers = False
        pointer = Ty("Ptr", Ty("u8"))
        node = Node("name", TOKEN, "x", attrs={"resolved": pointer, "bare": Ty("MutPtr")})
        made.node(node, {})
        self.assertEqual(node.attrs, {"resolved": pointer, "bare": Ty("MutPtr")})

    def test_subclassed_members_and_attributes_take_the_general_path(self):
        class Named(Ty): pass
        class Attrs(dict): pass
        class Rows(list): pass
        mapping = {"T": Ty("u8")}
        node = Node("name", TOKEN, "x", attrs={"resolved": Named("T"), "rows": Rows([Ty("T")])})
        lowerer().node(node, mapping)
        self.assertEqual(node.attrs, {"resolved": Ty("u8"), "rows": [Ty("u8")], "supplied_type": True})
        self.assertIs(type(node.attrs["rows"]), list)
        node = Node("name", TOKEN, "x", attrs=Attrs(resolved=Ty("T")))
        lowerer().node(node, mapping)
        self.assertEqual(node.attrs, {"resolved": Ty("u8"), "supplied_type": True})
        self.assertIs(type(node.attrs), dict)

    def test_supplied_type_marks_only_the_fresh_dict(self):
        mapping = {"T": Ty("Owner")}
        attrs = {"type": Ty("T"), "comptime": False, "mutable": False}
        param = Node("param", TOKEN, "value", attrs=attrs)
        lowerer().node(param, mapping)
        self.assertEqual(param.attrs, {"type": Ty("Owner"), "comptime": False, "mutable": False, "supplied_type": True})
        self.assertNotIn("supplied_type", attrs)
        for given in ({"Other": Ty("Owner")}, {}):
            plain = Node("param", TOKEN, "value", attrs=dict(attrs))
            lowerer().node(plain, given)
            self.assertNotIn("supplied_type", plain.attrs)

    def test_a_failed_substitution_leaves_the_attributes_in_place(self):
        made = lowerer()
        def failing(value, mapping):
            raise Fault("E103", "stop", TOKEN)
        made.subst = failing
        attrs = {"resolved": Ty("i32"), "view": Ty("slice", Ty("u8"))}
        node = Node("name", TOKEN, "x", attrs=attrs)
        with self.assertRaises(Fault):
            made.node(node, {})
        self.assertIs(node.attrs, attrs)
        self.assertEqual(attrs, {"resolved": Ty("i32"), "view": Ty("slice", Ty("u8"))})

    def test_integer_parameter_names_become_casts_only_under_a_mapping(self):
        name = Node("name", TOKEN, "N", attrs={"resolved": Ty("usize")})
        lowerer().node(name, {})
        self.assertEqual((name.kind, name.value, name.attrs), ("name", "N", {"resolved": Ty("usize")}))
        lowerer().node(name, {"N": 4})
        self.assertEqual((name.kind, name.value, name.children[0].value, name.attrs),
                         ("cast", None, 4, {"type": Ty("usize")}))


class RewrittenKindTest(unittest.TestCase):
    def test_rewritten_kinds_keep_their_rewrites(self):
        record = Node("record", TOKEN, "Pair", attrs={"resolved": Ty("Pair__1"), "instance_type": Ty("Pair__1"), "fields": {}})
        lowerer().node(record, {})
        self.assertEqual((record.value, record.attrs), ("Pair__1", {"resolved": Ty("Pair__1"), "fields": {}}))
        binding = Node("name", TOKEN, "b", attrs={"type": Ty("T")})
        arm = Node("arm", TOKEN, "Some", attrs={"enum_type": Ty("Maybe__2"), "bindings": [binding], "body": []})
        lowerer().node(arm, {"T": Ty("i8")})
        self.assertEqual(arm.attrs, {"bindings": [binding], "body": [], "enum": "Maybe__2"})
        self.assertEqual(binding.attrs, {"type": Ty("i8")})
        bound = Node("name", TOKEN, "b", attrs={"type": Ty("T")})
        destructure = Node("destructure", TOKEN, attrs={"bindings": [bound]})
        lowerer().node(destructure, {"T": Ty("i8")})
        self.assertEqual(bound.attrs, {"type": Ty("i8")})

    def test_every_other_kind_named_in_node_is_listed(self):
        # node() compares kinds only for the special forms; each must stay off the inline path.
        import inspect, re
        source = inspect.getsource(Lowerer.node)
        compared = set(re.findall(r'n\.kind == "(\w+)"', source))
        compared |= {kind for group in re.findall(r'n\.kind in \{([^}]*)\}', source) for kind in re.findall(r'"(\w+)"', group)}
        self.assertEqual(compared, set(ir_module._LOWERED_REWRITTEN_KINDS))


class LoweredProgramTest(unittest.TestCase):
    def test_owned_lowering_transfers_functions_and_replaces_every_attribute_dict(self):
        checker = checked()
        transferred = {name: fn for name, fn in checker.functions.items()
                       if not any(p.attrs["comptime"] for p in fn.attrs["params"])}
        self.assertEqual(sorted(transferred), ["main", "total"])
        # Held so that no new dict can reuse an old address.
        old = {name: [(node, node.attrs) for node in nodes(fn)] for name, fn in transferred.items()}
        ir = _lower_owned_fresh(checker)
        for name, fn in transferred.items():
            self.assertIs(ir.functions[name], fn)  # eligibility is unchanged
            held = {id(attrs) for _, attrs in old[name]}
            lowered = {id(node) for node in nodes(fn)}
            self.assertGreater(len(lowered), 10)
            for node in nodes(fn):
                self.assertNotIn(id(node.attrs), held, (name, node.kind))
            # A replaced callee name is no longer part of the function.
            kept = [(node, attrs) for node, attrs in old[name] if id(node) in lowered]
            self.assertGreater(len(kept), 10)
            for node, attrs in kept:
                self.assertIsNot(node.attrs, attrs, (name, node.kind))

    def test_public_lowering_leaves_the_checked_functions_alone(self):
        checker = checked()
        before = {name: fn.dump() for name, fn in checker.functions.items()}
        source = {id(node) for fn in checker.functions.values() for node in nodes(fn)}
        ir = lower(checker)
        self.assertEqual({name: fn.dump() for name, fn in checker.functions.items()}, before)
        for name, fn in ir.functions.items():
            for node in nodes(fn):
                self.assertNotIn(id(node), source, (name, node.kind))

    def test_owned_and_public_lowering_agree(self):
        public = lower(checked()).dump()
        owned = _lower_owned_fresh(checked()).dump()
        self.assertEqual(owned, public)
        self.assertIn("pick__ct_", " ".join(fn["value"] for fn in owned["functions"]))

    def test_lowering_visits_each_node_once_and_skips_subst_for_plain_types(self):
        checker = checked()
        visits, substituted = [], []
        node, subst = Lowerer.node, Lowerer.subst
        def counted_node(self, n, mapping):
            visits.append(id(n))
            return node(self, n, mapping)
        def counted_subst(self, value, mapping):
            substituted.append(value)
            return subst(self, value, mapping)
        Lowerer.node, Lowerer.subst = counted_node, counted_subst
        try:
            _lower_owned_fresh(checker)
        finally:
            Lowerer.node, Lowerer.subst = node, subst
        self.assertEqual(len(visits), len(set(visits)))
        # One call per attribute dict and atomic type was the old floor.
        self.assertLess(len(substituted), len(visits))


if __name__ == "__main__":
    unittest.main()

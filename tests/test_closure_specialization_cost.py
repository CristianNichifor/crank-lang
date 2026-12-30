"""Small regressions for specialization of forwarded generic callbacks."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend import closures
from crank_lang.frontend.frontend import Node, Parser, Ty


class SpecializationCostTests(unittest.TestCase):
    def test_type_leaf_repair_does_not_rescan_unrelated_syntax(self):
        class Counted(Node):
            reads = 0

            def __getattribute__(self, key):
                if key == "kind": self.reads += 1
                return super().__getattribute__(key)

        fn = Parser("fn example() { pass(T, value, T) }").program().children[0]
        siblings = [Counted("literal", fn.token, i) for i in range(32)]
        fn.attrs["metadata"] = siblings
        checker = SimpleNamespace(substitute=lambda ty, mapping: ty)
        walk = closures._instantiate(checker, fn, {"T": Ty("u8")})
        self.assertEqual([node.reads for node in siblings], [1] * 32)
        self.assertEqual(list(map(id, walk)), list(map(id, closures._nodes(fn.children))))
        self.assertEqual([node.value for node in walk if node.kind == "name"].count("u8"), 2)

    def test_type_name_shared_with_earlier_attribute_forces_fresh_walk(self):
        fn = Parser("fn example() { pass(T) }").program().children[0]
        args = fn.children[0].children[0].children
        fn.attrs["metadata"] = args[1]
        checker = SimpleNamespace(substitute=lambda ty, mapping: ty)
        self.assertIsNone(closures._instantiate(checker, fn, {"T": Ty("u8")}))
        self.assertEqual(fn.attrs["metadata"].value, "T")
        self.assertEqual(args[1].value, "u8")

    def test_forwarded_clone_and_repeat_probe_scope_without_copying_it(self):
        class Scope:
            shadow = None

            def __contains__(self, name):
                return name == self.shadow

            def __iter__(self):
                raise AssertionError("enumerated caller locals")

        source = "fn apply(f: ref fn(i32) -> i32) -> i32 { return f(1) }"
        template = Parser(source).program().children[0]
        token = template.token
        want = template.attrs["params"][0].attrs["type"]
        scope = Scope()
        checker = SimpleNamespace(closure_templates={"apply": template}, scopes=[scope],
                                  current=Node("fn", token, "caller"), closure_count=0, generics=set(),
                                  functions={}, made_names={}, program=Node("program", token),
                                  chains=SimpleNamespace(record_checked=lambda *a, **k: None))
        with patch.object(closures, "is_ref_fn_param", wraps=closures.is_ref_fn_param) as classify:
            for repeated in (False, True):
                arg = closures._forwarding_literal(token, "arg0", [], want)
                head = arg.children[0].children[0].children[0]
                self.assertTrue(head.attrs["names_top_level"])
                call = Node("call", token, children=[Node("name", token, "apply"), arg])
                closures.specialise_call(checker, call)
                self.assertTrue(call.attrs["forwards_closures"])
                self.assertEqual("names_top_level" in call.children[0].attrs, repeated)
                scope.shadow = call.children[0].value
            self.assertEqual(classify.call_count, 2)
        self.assertEqual(len(checker.program.children), 1)

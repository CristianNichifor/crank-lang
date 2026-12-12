import unittest

from crank_lang.backends.shared.backend_arena import uses_arena
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.ir.ir import ProgramIR


class BackendFeatureWalkTests(unittest.TestCase):
    def setUp(self):
        self.token = Token("identifier", "test", 0, 4, 1, 1)

    def function(self, **attrs):
        return Node("function", self.token, attrs=attrs)

    def typed_node(self, ty):
        return Node("literal", self.token, attrs={"type": ty})

    def test_scalar_and_nested_array_types_without_arena_are_false(self):
        ir = ProgramIR(functions={"f": self.function(
            params=[self.typed_node(Ty("i32"))],
            body=[self.typed_node(Ty("array", Ty("array", Ty("u8"))))],
        )})

        self.assertFalse(uses_arena(ir))

    def test_nested_array_element_and_generic_arguments_are_walked(self):
        cases = (
            Ty("array", Ty("array", Ty("Arena"))),
            Ty("Container", args=(Ty("Wrapper", args=(Ty("Allocator"),)),)),
        )
        for ty in cases:
            with self.subTest(ty=ty):
                ir = ProgramIR(functions={"f": self.function(
                    body=[self.typed_node(ty)],
                )})
                self.assertTrue(uses_arena(ir))

    def test_shared_composite_dag_and_context_metadata_are_walked(self):
        shared = {"type": Ty("array", Ty("SystemAllocator"))}
        context_node = Node("context", self.token, attrs={
            "metadata": {"resolved": (shared, shared)},
        })
        ir = ProgramIR(functions={"f": self.function(context=context_node)})

        self.assertTrue(uses_arena(ir))

    def test_exact_runtime_call_names_are_feature_flags(self):
        expected = {
            "arena", "arena_from_slice", "arena_reserve", "arena_remaining",
            "arena_reset", "system_allocator", "allocator_reserve",
            "allocator_bytebuf_with_capacity",
        }
        for name in sorted(expected):
            with self.subTest(name=name):
                callee = Node("name", self.token, name)
                call = Node("call", self.token, children=[callee])
                ir = ProgramIR(functions={"f": self.function(body=[call])})
                self.assertTrue(uses_arena(ir))

        for name in ("arena_other", "allocator_other", "unrelated"):
            with self.subTest(name=name):
                callee = Node("name", self.token, name)
                call = Node("call", self.token, children=[callee])
                ir = ProgramIR(functions={"f": self.function(body=[call])})
                self.assertFalse(uses_arena(ir))


if __name__ == "__main__":
    unittest.main()

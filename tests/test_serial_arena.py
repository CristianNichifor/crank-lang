"""The feature walks of backend_arena read shared values once and detect the same capabilities."""
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.backend_arena import (
    direct_heap_calls, uses_allocator_authority, uses_arena, uses_fixed_regions, uses_regions_and_authority,
    without_unused_arena)
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import ProgramIR

TOKEN = Token("identifier", "test", 0, 4, 1, 1)


def call(name, *operands, **attrs):
    return Node("call", TOKEN, children=[Node("name", TOKEN, name), *operands], attrs=attrs)


def parameter(ty):
    return Node("param", TOKEN, "p", attrs={"type": ty})


def function(*body, params=(), **attrs):
    return Node("function", TOKEN, children=list(body), attrs={"params": list(params), **attrs})


def program(**functions):
    return ProgramIR(functions=functions)


class DirectHeapWalkTests(unittest.TestCase):
    def test_attribute_types_scalars_and_containers_are_all_read(self):
        plain = {"resolved": Ty("i32"), "mutable": True, "callee": "f", "tag": 3, "ratio": 1.5, "using": None}
        cases = {
            "no arena": (plain, False),
            "type attribute": ({**plain, "resolved": Ty("Arena")}, True),
            "nested type attribute": ({**plain, "resolved": Ty("buffer", Ty("array", Ty("Allocator")))}, True),
            "generic argument": ({**plain, "resolved": Ty("Box", args=(Ty("i32"), Ty("NativeAllocator")))}, True),
            "type in a list": ({**plain, "types": [Ty("i32"), Ty("Arena")]}, True),
            "type in a tuple in a dict": ({**plain, "metadata": {"resolved": (Ty("u8"), Ty("SystemAllocator"))}}, True),
            "call in an attribute": ({**plain, "body": [call("arena_reserve")]}, True),
        }
        for name, (attrs, expected) in cases.items():
            with self.subTest(name):
                ir = program(f=function(Node("literal", TOKEN, attrs=attrs)))
                self.assertEqual(direct_heap_calls(ir), (ir, expected))
                self.assertEqual(uses_arena(ir), expected)
                self.assertIs(without_unused_arena(ir), ir)

    def test_a_type_after_an_arena_type_does_not_clear_the_flag(self):
        # The plain type is read after the arena type whichever way the attributes are ordered.
        for attrs in ({"type": Ty("Arena"), "resolved": Ty("i32")}, {"resolved": Ty("i32"), "type": Ty("Arena")}):
            ir = program(f=function(Node("literal", TOKEN, attrs=attrs), Node("literal", TOKEN, attrs={"resolved": Ty("u8")})))
            self.assertEqual(direct_heap_calls(ir), (ir, True))

    def test_one_shared_type_and_dag_serve_every_function(self):
        shared_type = Ty("array", Ty("Arena"))
        shared = {"resolved": (shared_type, shared_type)}
        node = Node("literal", TOKEN, attrs={"metadata": shared, "resolved": shared_type})
        clean = Ty("array", Ty("u8"))
        ir = program(a=function(Node("literal", TOKEN, attrs={"resolved": clean})),
                     b=function(Node("literal", TOKEN, attrs={"resolved": clean}), node, node))
        self.assertEqual(direct_heap_calls(ir), (ir, True))
        self.assertEqual(shared, {"resolved": (shared_type, shared_type)})
        self.assertEqual(node.attrs, {"metadata": shared, "resolved": shared_type})
        ir = program(a=function(Node("literal", TOKEN, attrs={"resolved": clean})),
                     b=function(Node("literal", TOKEN, attrs={"resolved": clean, "metadata": {"resolved": (clean, clean)}})))
        self.assertEqual(direct_heap_calls(ir), (ir, False))

    def test_subclasses_of_walked_and_scalar_classes_keep_their_category(self):
        class Kept(dict): pass
        class Count(int): pass
        ir = program(f=function(Node("literal", TOKEN, attrs={"metadata": Kept(inner=[Ty("Arena")]), "count": Count(2)})))
        self.assertEqual(direct_heap_calls(ir), (ir, True))
        ir = program(f=function(Node("literal", TOKEN, attrs={"metadata": Kept(inner=[Ty("i32")]), "count": Count(2)})))
        self.assertEqual(direct_heap_calls(ir), (ir, False))

    def test_a_lent_heap_is_a_holder_and_other_storage_is_not(self):
        lent = function(call("allocator_reserve", Node("name", TOKEN, "p", attrs={"resolved": Ty("Allocator")})),
                        params=[parameter(Ty("Allocator"))])
        ir = program(f=lent)
        direct, arena = direct_heap_calls(ir)
        self.assertFalse(arena)
        self.assertIsNot(direct, ir)
        self.assertEqual(direct.functions["f"].attrs["params"][0].attrs["type"], Ty("usize"))
        self.assertEqual(lent.attrs["params"][0].attrs["type"], Ty("Allocator"))  # the input is not rewritten
        ir = program(f=function(call("arena"), params=[parameter(Ty("Allocator"))]))
        self.assertEqual(direct_heap_calls(ir), (ir, True))


class RegionAndAuthorityWalkTests(unittest.TestCase):
    def flags(self, ir):
        both = uses_regions_and_authority(ir)
        self.assertEqual(both, (uses_fixed_regions(ir), uses_allocator_authority(ir)))
        return both

    def test_fields_body_and_else_are_walked_and_other_attributes_are_not(self):
        region, authority = call("arena_from_slice"), call("system_allocator")
        for key, value in (("fields", {"x": region, "y": authority}), ("body", [region, authority]),
                           ("else", [region, authority]), ("body", (region, authority))):
            with self.subTest(key=key):
                self.assertEqual(self.flags(program(f=function(Node("if", TOKEN, attrs={key: value})))), (True, True))
        for key, value in (("metadata", [region, authority]), ("fields", {}), ("body", []), ("else", ())):
            with self.subTest(key=key):
                self.assertEqual(self.flags(program(f=function(Node("if", TOKEN, attrs={key: value})))), (False, False))

    def test_parameters_grant_authority_only_by_type(self):
        for ty, expected in ((Ty("Allocator"), True), (Ty("SystemAllocator"), True), (Ty("NativeAllocator"), True),
                             (Ty("Arena"), False), (Ty("i32"), False)):
            with self.subTest(ty=ty):
                self.assertEqual(self.flags(program(f=function(params=[parameter(ty)]))), (False, expected))
        self.assertEqual(self.flags(program(f=function())), (False, False))

    def test_the_callee_and_type_operand_are_not_operands(self):
        region = call("arena_from_address")
        self.assertEqual(self.flags(program(f=function(call("native_allocator", region, call("allocator_of"))))), (False, True))
        self.assertEqual(self.flags(program(f=function(call("native_allocator", call("allocator_of"), region)))), (True, False))
        self.assertEqual(self.flags(program(f=function(call("plain", region, call("os.args"))))), (True, True))
        self.assertEqual(self.flags(program(f=function(call("plain")))), (False, False))


PROGRAMS = {
    "plain": ("fn main() { print(7) }\n", False),
    "system heap": ('''import "base:mem"
fn reserved(space: mut Allocator) -> usize {
    let data = buffer.reserve(u8, mut space, 4) catch return 0
    return data.len
}
fn main() { mut space = system_allocator() print(reserved(mut space)) }
''', False),
    "arena": ('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn filled() -> Error!usize {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let data = try buffer.reserve(u8, mut space, 4)
    return data.len
}
fn main() { print(filled() catch 0) }
''', True),
}


class RuntimeSelectionTests(unittest.TestCase):
    def test_both_backends_select_the_same_runtime(self):
        for name, (source, expected) in PROGRAMS.items():
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "main.crk"
                path.write_text(source)
                for make in (CBackend, DirectWasmBackend):
                    with self.subTest(name, backend=make.__name__):
                        backend = make(compile_path(path)[1])
                        self.assertEqual(backend.arena_enabled, expected)
                        self.assertEqual(backend.region_enabled, False)


if __name__ == "__main__":
    unittest.main()

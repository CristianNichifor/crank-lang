"""a296: the backend_arena feature walks read attribute values in place and still reach every arena use."""
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.backend_arena import (
    direct_heap_calls, uses_allocator_authority, uses_arena, uses_fixed_regions, uses_regions_and_authority)
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import ProgramIR

TOKEN = Token("identifier", "test", 0, 4, 1, 1)


def call(name, *operands, **attrs):
    return Node("call", TOKEN, children=[Node("name", TOKEN, name), *operands], attrs=attrs)


def function(*body, params=(), **attrs):
    return Node("function", TOKEN, children=list(body), attrs={"params": list(params), **attrs})


def program(**functions):
    return ProgramIR(functions=functions)


def literal(**attrs):
    return Node("literal", TOKEN, attrs=attrs)


class ArenaWalkTests(unittest.TestCase):
    def both(self, ir):
        """uses_arena, checked against the per-function walk of direct_heap_calls."""
        found = uses_arena(ir)
        self.assertEqual(direct_heap_calls(ir), (ir, found))
        return found

    def test_a_list_of_an_attribute_is_read_past_its_scalars(self):
        cases = {
            "scalars only": ([1, "x", None, True, 2.5], False),
            "empty": ([], False),
            "type after scalars": ([1, 2, Ty("Arena")], True),
            "nested type after scalars": ([3, Ty("buffer", Ty("array", Ty("Allocator")))], True),
            "generic argument": ([None, Ty("Box", args=(Ty("i32"), Ty("NativeAllocator")))], True),
            "plain type": ([1, Ty("Box", args=(Ty("i32"),))], False),
            "call between scalars": ([1, call("arena_reset"), 2], True),
            "plain call": ([1, call("plain"), 2], False),
            "list in a list": ([1, [2, [3, Ty("SystemAllocator")]]], True),
            "dict in a list": ([1, {"a": 2, "b": (3, call("system_allocator"))}], True),
            "tuple in a list": ([(1, 2), (3, Ty("u8"))], False),
        }
        for name, (items, expected) in cases.items():
            with self.subTest(name):
                before = list(items)
                self.assertEqual(self.both(program(f=function(literal(resolved=Ty("i32"), live_after=items)))), expected)
                self.assertEqual(items, before)  # the walk filters a copy

    def test_one_list_shared_by_many_nodes_is_read_and_left_alone(self):
        for last, expected in ((Ty("Arena"), True), (Ty("i32"), False)):
            shared = [1, 2, last]
            nodes = [literal(live_before=shared, live_after=shared, binding=index) for index in range(4)]
            ir = program(a=function(*nodes), b=function(literal(deferred_live=shared)))
            with self.subTest(last=last.name):
                self.assertEqual(self.both(ir), expected)
                self.assertEqual(shared, [1, 2, last])

    def test_subclasses_keep_their_category_wherever_they_are_met(self):
        class Kept(list): pass
        class Named(Ty): pass
        class Call(Node): pass
        class Count(int): pass
        class Label(str): pass
        arena_call = Call("call", TOKEN, children=[Node("name", TOKEN, "arena")])
        cases = {
            "list subclass": (Kept([1, Ty("Arena")]), True),
            "plain list subclass": (Kept([1, Ty("i32"), Count(3), Label("arena")]), False),
            "type subclass": (Named("Allocator"), True),
            "type subclass in a list": ([Count(1), Named("array", Named("Arena"))], True),
            "plain type subclass": ([Named("array", Named("u8"))], False),
            "node subclass": (arena_call, True),
            "node subclass in a list": ([Label("x"), arena_call], True),
            "scalar subclasses": ([Count(1), Label("system_allocator")], False),
        }
        for name, (value, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.both(program(f=function(literal(metadata=value)))), expected)

    def test_a_type_met_twice_is_judged_the_same_each_time(self):
        clean, arena = Ty("array", Ty("u8")), Ty("array", Ty("Arena"))
        ir = program(a=function(literal(resolved=clean), literal(resolved=clean, types=[clean, clean])),
                     b=function(literal(resolved=clean), literal(types=[clean, arena]), literal(resolved=arena)))
        self.assertTrue(self.both(ir))
        ir = program(a=function(literal(resolved=clean), literal(resolved=clean, types=[clean, clean])),
                     b=function(literal(resolved=clean, context={"held": (clean, [clean])})))
        self.assertFalse(self.both(ir))

    def test_an_arena_call_is_found_below_a_plain_call_and_in_any_attribute(self):
        deep = call("plain", call("other", Node("prefix", TOKEN, "mut", children=[call("arena_remaining")])))
        self.assertTrue(self.both(program(f=function(deep))))
        for key in ("body", "else", "fields", "handler", "live_after"):
            holder = {"x": deep} if key == "fields" else [deep]
            with self.subTest(key=key):
                self.assertTrue(self.both(program(f=function(Node("if", TOKEN, attrs={key: holder})))))
        self.assertFalse(self.both(program(f=function(call("plain", call("other"))))))

    def test_a_signature_miss_still_walks_the_body(self):
        params = [Node("param", TOKEN, "p", attrs={"type": Ty("i32")})]
        ir = program(f=function(literal(resolved=Ty("Arena")), params=params, **{"return": Ty("i32")}))
        self.assertTrue(uses_arena(ir))
        ir = program(f=function(literal(resolved=Ty("i32")), params=params, **{"return": Ty("i32")}))
        self.assertFalse(uses_arena(ir))


class RegionAndAuthorityWalkTests(unittest.TestCase):
    def flags(self, ir):
        both = uses_regions_and_authority(ir)
        self.assertEqual(both, (uses_fixed_regions(ir), uses_allocator_authority(ir)))
        return both

    def test_children_are_walked_whatever_attributes_a_node_holds(self):
        region, authority = call("arena_from_slice"), call("system_allocator")
        for attrs in ({}, {"resolved": Ty("i32")}, {"resolved": Ty("i32"), "binding": 3, "live_after": [1]},
                      {"body": []}, {"else": None}, {"fields": {}, "params": []}):
            with self.subTest(attrs=sorted(attrs)):
                holder = Node("expr", TOKEN, children=[Node("prefix", TOKEN, "mut", children=[region, authority])],
                              attrs=dict(attrs))
                self.assertEqual(self.flags(program(f=function(holder))), (True, True))

    def test_each_read_attribute_is_walked_beside_others_it_does_not_read(self):
        region, authority = call("arena_from_address"), call("allocator_of")
        plain = {"resolved": Ty("i32"), "binding": 1, "metadata": [call("arena_from_slice"), call("os.env")]}
        for key, value in (("fields", {"x": region, "y": authority}), ("body", [region, authority]),
                           ("else", [region, authority])):
            with self.subTest(key=key):
                node = Node("if", TOKEN, attrs={**plain, key: value})
                self.assertEqual(self.flags(program(f=function(node))), (True, True))
        self.assertEqual(self.flags(program(f=function(Node("if", TOKEN, attrs=plain)))), (False, False))

    def test_parameters_grant_authority_beside_a_walked_body(self):
        inner = Node("closure", TOKEN, attrs={"params": [Node("param", TOKEN, "p", attrs={"type": Ty("Allocator")})],
                                               "body": [call("arena_from_slice")]})
        self.assertEqual(self.flags(program(f=function(inner))), (True, True))
        inner = Node("closure", TOKEN, attrs={"params": [Node("param", TOKEN, "p", attrs={"type": Ty("Arena")})],
                                               "body": [call("plain")]})
        self.assertEqual(self.flags(program(f=function(inner))), (False, False))

    def test_the_callee_and_type_operand_stay_outside_the_walk(self):
        region = call("arena_from_slice")
        self.assertEqual(self.flags(program(f=function(call("native_allocator", region, call("plain", call("os.args")))))),
                         (False, True))
        self.assertEqual(self.flags(program(f=function(call("plain", call("plain", region))))), (True, False))


PROGRAMS = {
    # name: (source, arena runtime, fixed regions)
    "plain": ("fn main() { print(7) }\n", False, False),
    "arena only through a helper": ('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn filled(space: mut Allocator) -> Error!usize {
    let data = try buffer.reserve(u8, mut space, 4)
    return data.len
}
fn through() -> Error!usize {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    return try filled(mut space)
}
fn main() { print(through() catch 0) }
''', True, False),
    "fixed region": ('''import "base:mem"
fn work() -> mem.ArenaError!i32 {
    mut raw = [64]u8 { repeat 85 }
    mut space = try arena_from_slice(mut raw)
    mut data = try buffer.reserve(u8, mut space, 1)
    try buffer.push(mut data, 47 as u8)
    return data[0] as i32
}
fn main() { print(work() catch -1) }
''', True, True),
    "arena that main never reaches": ('''import "base:mem"
fn unused() -> mem.ArenaError!usize {
    mut raw = [64]u8 { repeat 0 }
    mut space = try arena_from_slice(mut raw)
    return arena_remaining(mut space)
}
fn main() { print(7) }
''', False, False),
}


class RuntimeSelectionTests(unittest.TestCase):
    def test_native_and_wasm_select_the_same_runtime(self):
        for name, (source, arena, region) in PROGRAMS.items():
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "main.crk"
                path.write_text(source)
                for make in (CBackend, DirectWasmBackend):
                    with self.subTest(name, backend=make.__name__):
                        backend = make(compile_path(path)[1])
                        self.assertEqual(backend.arena_enabled, arena)
                        self.assertEqual(backend.region_enabled, region)

    def test_a_whole_program_keeps_the_arena_of_an_unreached_function(self):
        source = PROGRAMS["arena that main never reaches"][0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            backend = CBackend(compile_path(path)[1], whole=True)
            self.assertTrue(backend.arena_enabled)
            self.assertTrue(backend.region_enabled)


if __name__ == "__main__":
    unittest.main()

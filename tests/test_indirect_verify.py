"""Corrupt concrete function-value calls after front-end validation."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Node, Ty, function_type
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import BorrowedDispatch, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, nodes, verification


SOURCE = """type Point { x: i32 }
fn identity(v: Point) -> Point { return v }
fn run(f: fn(Point) -> Point, p: Point) -> Point { return f(p) }
fn main() -> i32 {
    let f = identity
    let q = Point { x: 7 }
    return run(f, f(move q)).x
}
"""


class IndirectVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            cls.ir = lower(compile_path(path)[1])
            fixture = Path(__file__).parent / "fixtures" / "borrowed-dispatch-record.crk"
            cls.dispatch = lower(compile_path(fixture)[1], borrowed_dispatch=BorrowedDispatch("Apply", ("Counter",)))

    def test_function_values_bound_by_loops_arms_and_destructuring(self):
        head = "type R { g: fn(i32) -> i32 }\nenum E { A(fn(i32) -> i32), B }\nfn dbl(x: i32) -> i32 { return x * 2 }\nfn main() {\n"
        for body in ("let a = [2]fn(i32) -> i32 { dbl, dbl } for h in a { print(h(4)) }",
                     "let r = R { g: dbl } let R { g } = r print(g(3))",
                     "let e = E.A(dbl) match e { E.A(x) { print(x(1)) } E.B { print(0) } }"):
            with self.subTest(body=body), TemporaryDirectory() as folder, verification("native"):
                path = Path(folder) / "main.crk"
                path.write_text(head + body + "\n}\n")
                _, checker, diagnostics, _ = compile_path(path)
                self.assertEqual(diagnostics, [])
                concrete_calls(lower(checker), "replay")

    def test_valid_verification_is_read_only(self):
        for ir in (self.ir, self.dispatch):
            before = ir.dump()
            concrete_calls(ir, "replay")
            self.assertEqual(ir.dump(), before)

    def test_indirect_call_corruptions(self):
        for defect, message in (("arity", "wrong arity"), ("result", "result type"), ("argument", "argument"),
                                ("mode", "copied arguments"), ("marker", "invalid indirect call target"),
                                ("owner", "copy an owner"), ("loan", "transfer a loan"),
                                ("local", "local declaration")):
            with self.subTest(defect), verification("native"):
                ir = deepcopy(self.ir)
                call = ir.functions["run"].children[0].children[0]
                callee, arg = call.children
                if defect == "arity":
                    call.children.pop()
                elif defect == "result":
                    call.attrs["resolved"] = Ty("i32")
                elif defect == "argument":
                    arg.attrs["resolved"] = Ty("i32")
                elif defect == "mode":
                    call.children[1] = Node("prefix", arg.token, "mut", [arg], dict(resolved=Ty("Point")))
                elif defect == "marker":
                    del call.attrs["indirect"]
                else:
                    part = {"owner": Ty("buffer", Ty("u8")), "loan": Ty("slice", Ty("u8")), "local": Ty("i32")}[defect]
                    callee.attrs["resolved"] = function_type((part,), Ty("Point"))
                    arg.attrs["resolved"] = part
                with self.assertRaisesRegex(IRInvariantError, "specialization.*function run.*" + message):
                    concrete_calls(ir, "specialization")

    def test_function_reference_requires_matching_signature(self):
        ir = deepcopy(self.ir)
        ir.functions["identity"].attrs["return"] = Ty("i32")
        with self.assertRaisesRegex(IRInvariantError, "target signature"):
            concrete_calls(ir, "specialization")

    def test_function_reference_requires_matching_target_at_backend_entry(self):
        ir = deepcopy(self.ir)
        ir.functions["identity"].attrs["params"][0].attrs["readonly"] = True
        with verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "Direct Wasm input.*by-value target"):
            DirectWasmBackend(ir)

    def test_bound_reference_retains_receiver_origin(self):
        ir = deepcopy(self.dispatch)
        current = next(n for n in nodes(ir.functions["main"].children) if n.kind == "bind" and n.value == "current")
        ir.binding_info[current.attrs["binding"]]["origins"].clear()
        with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
            concrete_calls(ir, "borrowed dispatch")

    def test_mutable_slice_and_projected_descriptor_receiver_origins(self):
        source = """type Counter { value: i32 }
type Shelf { items: []Counter, more: []Counter }
trait Read { fn current(self: ref Self) -> ref i32 }
impl Read for Counter {
    fn current(self: ref Self) -> ref i32 { return ref self.value }
}
fn crop(items: []Counter) -> []Counter { return items[0..1] }
fn saved_crop(items: []Counter) -> []Counter {
    let alias = items
    let first = alias[0..1]
    return first
}
fn inspect(flag: bool, cursor: mut []Counter) {
    let a = [1]Counter { Counter { value: 1 } }
    let b = [1]Counter { Counter { value: 2 } }
    let b_view = view(b)
    let shelf = Shelf { items: a[0..], more: b_view }
    let field = Read.current(shelf.items[0])
    let another = Read.current(shelf.more[0])
    print(field, another)
    let direct = crop(b_view)
    let direct_result = Read.current(direct[0])
    print(direct_result)
    let cropped = saved_crop(b_view)
    mut window = Shelf { items: a[0..], more: cropped }
    window = Shelf { items: cropped, more: a[0..] }
    let rebound = Read.current(window.items[0])
    print(rebound)
    let incoming = Read.current(cursor[0])
    print(incoming)
    cursor = a[0..]
    let saved = cursor[0..]
    let before = Read.current(cursor[0])
    print(before)
    cursor = b[0..]
    let retained = Read.current(saved[0])
    print(retained)
    let after = Read.current(cursor[0])
    print(after)
    if flag { cursor = a[0..] }
    let merged = Read.current(cursor[0])
    print(merged)
}
fn main() {}
"""
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(source)
            original = lower(compile_path(path)[1], borrowed_dispatch=BorrowedDispatch("Read", ("Counter",)))
            before = original.dump()
            concrete_calls(original, "replay")
            self.assertEqual(original.dump(), before)
        fn = original.functions["inspect"]
        bindings = {n.value: n.attrs["binding"] for n in nodes(fn.children) if n.kind == "bind"}
        bindings["cursor"] = fn.attrs["params"][1].attrs["binding"]
        for label, missing in (("incoming", "cursor"), ("field", "a"), ("another", "b"),
                               ("direct_result", "b"), ("rebound", "b"),
                               ("before", "a"), ("retained", "a"), ("after", "b"),
                               ("merged", "a"), ("merged", "b")):
            with self.subTest(binding=label, missing=missing):
                ir = deepcopy(original)
                ir.binding_info[bindings[label]]["origins"].remove(bindings[missing])
                with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
                    concrete_calls(ir, "borrowed dispatch")

    def test_projected_and_aliased_receivers_retain_the_original_storage(self):
        source = """type Counter { value: i32 }
type Holder { counter: Counter }
error Check { Skipped }
trait Read {
    fn current(self: ref Self) -> ref i32
    fn checked(self: ref Self) -> Check!ref i32
}
impl Read for Counter {
    fn current(self: ref Self) -> ref i32 { return ref self.value }
    fn checked(self: ref Self) -> Check!ref i32 { return ref self.value }
}
fn inspect(param: ref Holder, counters: []Counter) {
    let from_param = Read.current(param.counter)
    let from_param_index = Read.current(counters[0])
    print(from_param, from_param_index)
}
fn main() {
    let holder = Holder { counter: Counter { value: 1 } }
    let items = [1]Counter { Counter { value: 2 } }
    let alias = ref holder.counter
    let chain = ref alias
    let view = items[0..]
    inspect(ref holder, view)
    let field = Read.current(holder.counter)
    let element = Read.current(items[0])
    let from_chain = Read.current(chain)
    let from_slice = Read.current(view[0])
    let fallible = Read.checked(chain) catch { return }
    print(field, element, from_chain, from_slice, fallible)
}
"""
        with TemporaryDirectory() as folder, verification("native"):
            path = Path(folder) / "main.crk"
            path.write_text(source)
            checker = compile_path(path)[1]
            original = lower(checker, borrowed_dispatch=BorrowedDispatch("Read", ("Counter",)))
            before = original.dump()
            concrete_calls(original, "replay")
            self.assertEqual(original.dump(), before)
        for label in ("field", "element", "from_chain", "from_slice", "@catch_", "from_param", "from_param_index"):
            with self.subTest(binding=label):
                ir = deepcopy(original)
                name = "inspect" if label.startswith("from_param") else "main"
                bindings = {n.value: n.attrs["binding"] for n in nodes(ir.functions[name].children)
                            if n.kind == "bind"}
                target = (next(v for k, v in bindings.items() if k.startswith("@catch_"))
                          if label == "@catch_" else bindings[label])
                # A nonempty but unrelated descriptor is not the owning storage.
                ir.binding_info[target]["origins"] = {bindings.get("chain", target)}
                with self.assertRaisesRegex(IRInvariantError, "omits the receiver origin"):
                    concrete_calls(ir, "borrowed dispatch")

    def test_typed_success_borrow_keeps_the_receiver(self):
        for defect in ("loan", "environment", "adapter"):
            with self.subTest(defect):
                ir = deepcopy(self.dispatch)
                call = next(n for n in nodes(ir.functions["main"].children)
                            if n.kind == "call" and n.attrs.get("callee", "").startswith("__borrow_route_")
                            and n.attrs["resolved"].name == "error" and n.attrs["resolved"].elem.name == "ref")
                if defect == "loan":
                    call.children[2].attrs["mut_place"] = True
                elif defect == "adapter":
                    del ir.functions[call.children[1].value].attrs["indirect_target"]
                else:
                    route = ir.functions[call.attrs["callee"]]
                    route.children[0].children[0].children[1].attrs["binding"] = -1
                with self.assertRaisesRegex(IRInvariantError, "receiver"):
                    concrete_calls(ir, "borrowed dispatch")

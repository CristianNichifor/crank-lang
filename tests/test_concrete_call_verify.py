"""Call contracts survive specialization and pre-lowered backend handoff."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Node, Ty, function_type
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, nodes, verification
from tools.checks.conformance import checked


SOURCE = """type Pair { n: i32 }
error First { Empty }
error Second { Empty }
fn load(x: ref i32) -> First!i32 { return x }
fn another(x: ref i32) -> First!i32 { return x }
fn bump(x: mut i32) { x += 1 }
fn inc(x: i32) -> i32 { return x + 1 }
fn main() -> i32 {
    mut n = 1
    bump(mut n)
    let v = load(n) catch 0
    if n > 0 {
        let local = inc
        return local(v)
    }
    let alias = inc
    return alias(v)
}
"""


class ConcreteCallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with TemporaryDirectory() as work, verification("native"):
            path = Path(work) / "main.crk"
            path.write_text(SOURCE)
            cls.ir = checked(path)

    def setUp(self):
        self.program = deepcopy(self.ir)
        self.calls = {n.attrs["callee"]: n for n in nodes(self.program.functions["main"].children)
                      if n.kind == "call"}

    def reject(self, message):
        with self.assertRaisesRegex(IRInvariantError, "handoff.*" + message):
            concrete_calls(self.program, "handoff")

    def test_valid_branch_local_and_typed_call(self):
        concrete_calls(self.program, "handoff")
        self.assertEqual(self.ir.dump(), self.program.dump())

    def test_retarget_same_signature(self):
        self.calls["load"].children[0].value = "another"
        self.reject("different callee")

    def test_unknown_target_with_consistent_name(self):
        call = self.calls["load"]
        call.attrs["callee"] = call.children[0].value = "missing"
        self.reject("unresolved concrete instance")

    def test_missing_head(self):
        self.calls["load"].children.clear()
        self.reject("invalid concrete call head")

    def test_mutable_value_has_no_storage(self):
        wrapper = self.calls["bump"].children[1]
        wrapper.children[0] = Node("literal", wrapper.token, 1, attrs={"resolved": Ty("i32")})
        self.reject("requires storage")

    def test_two_modes(self):
        self.program.functions["bump"].attrs["params"][0].attrs["readonly"] = True
        self.reject("wrong borrow mode")

    def test_implicit_success_wrapping_cannot_change_storage(self):
        self.program.functions["load"].attrs["params"][0].attrs["type"] = self.calls["load"].attrs["resolved"]
        self.reject("storage type")

    def test_same_payload_different_error(self):
        self.calls["load"].attrs["resolved"] = Ty("error", Ty("i32"), Ty("Second"))
        self.reject("result type")

    def test_corrupted_nested_error_on_both_sides(self):
        bad = Ty("error", Ty("error", Ty("i32"), Ty("bool")), Ty("First"))
        self.calls["load"].attrs["resolved"] = bad
        self.program.functions["load"].attrs["return"] = bad
        self.reject("invalid error type")

    def test_indirect_out_of_scope(self):
        call = self.calls["fn value alias"]
        call.attrs["callee"] = "fn value local"
        call.children[0].value = "local"
        self.reject("local declaration")

    def test_record_result_needs_an_abi_slot(self):
        call = self.calls["fn value local"]
        call.children[0].attrs["resolved"] = function_type((Ty("i32"),) * 1000, Ty("Pair"))
        self.reject("exceeds 1000 ABI parameters")

    def test_indirect_wrong_identity(self):
        self.calls["fn value local"].children[0].attrs["binding"] = -1
        self.reject("local declaration")

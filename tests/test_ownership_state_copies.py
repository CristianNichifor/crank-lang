"""The ownership pass keeps branch isolation and operand loans while copying less state.

Protected operands are resolved only when a move asks, a short-circuit or catch
copies the state only when its right side ended a binding, and the affine test
is remembered for one check. Each case below pins a verdict that depends on one
of those paths, with its exact message, line and note.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend.frontend import Fault, Node, Ty
from crank_lang.ir.ir import ProgramIR
from crank_lang.semantics import ownership
from tools.checks.conformance import checked

HEAD = '''import "base:mem"

fn consume(data: Buffer(u8)) {}
fn empty(data: []u8) -> bool { return data.len == 0 }
fn pair(left: []u8, right: Buffer(u8)) -> bool { return left.len == 0 }
fn both(left: bool, right: bool) -> bool { return left and right }

fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let data = try buffer(u8, mut heap, 3)
    let other = try buffer(u8, mut heap, 3)
    mut total: i32 = 0
BODY
    return
}
'''
FIRST = HEAD[:HEAD.index("BODY")].count("\n") + 1  # line of the first BODY statement


def verdict(body):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "program.crk"
        path.write_text(HEAD.replace("BODY", body))
        try:
            checked(path)
        except Fault as fault:
            d = fault.diagnostic
            return (d.code, d.message, d.token.line - FIRST, tuple((text, token.line - FIRST) for text, token in d.notes))
    return None


class BranchIsolation(unittest.TestCase):
    def test_a_move_in_one_branch_does_not_reach_the_other(self):
        self.assertIsNone(verdict(
            "    if total > 1 { consume(move data) } else { if empty(data) { total += 1 }\n        consume(move data) }\n"
            "    if empty(other) { total += 1 }"))

    def test_a_move_on_one_path_ends_the_binding_after_the_join(self):
        for body in ("    if total > 1 { consume(move data) }\n    if empty(data) { total += 1 }",
                     "    if total > 1 { total += 1 } else { consume(move data) }\n    if empty(data) { total += 1 }"):
            self.assertEqual(verdict(body), (
                "E160", "Use of moved or possibly moved value 'data'", 1, (("'data' moved here", 0),)))

    def test_the_note_names_the_first_of_two_branch_moves(self):
        self.assertEqual(verdict(
            "    if total > 1 { consume(move data) } else {\n        consume(move data) }\n    consume(move data)"),
            ("E160", "Value 'data' was already moved", 2, (("'data' moved here", 0),)))

    def test_nested_branches_keep_outer_bindings_and_drop_inner_ones(self):
        self.assertIsNone(verdict(
            "    if total > 1 {\n        let inner = try buffer(u8, mut heap, 1)\n"
            "        if empty(inner) { consume(move inner) } else { consume(move inner) }\n    }\n"
            "    while total < 3 {\n        let inner = try buffer(u8, mut heap, 1)\n"
            "        if empty(data) { total += 2 }\n        consume(move inner)\n        total += 1\n    }\n"
            "    consume(move data)\n    consume(move other)"))

    def test_a_branch_that_leaves_keeps_its_moves(self):
        after = "\n    if empty(data) { total += 1 }\n    consume(move data)"
        for body in ("    if total > 1 { consume(move data) return }",
                     "    if total > 1 { total += 1 } else { consume(move data) fail mem.Error.OutOfMemory }",
                     "    if total > 1 { if total > 2 { consume(move data) return } else { return } }",
                     "    if total > 1 { consume(move data) while true { total += 1 } }",
                     "    for i in 0..2 { if total > 1 { consume(move data) return } }"):
            self.assertIsNone(verdict(body + after), body)

    def test_the_note_names_a_move_that_reaches_the_use(self):
        use = "\n    if empty(data) { total += 1 }"
        self.assertEqual(verdict("    if total > 1 { consume(move data) return }\n    if total > 2 { consume(move data) }" + use),
                         ("E160", "Use of moved or possibly moved value 'data'", 2, (("'data' moved here", 1),)))
        self.assertEqual(verdict("    if total > 1 { consume(move data) }\n    else { consume(move data) return }" + use),
                         ("E160", "Use of moved or possibly moved value 'data'", 2, (("'data' moved here", 0),)))
        self.assertEqual(verdict("    for i in 0..2 {\n    if total > 1 { consume(move data) break }\n    if total > 2 { consume(move data) return } }" + use),
                         ("E160", "Use of moved or possibly moved value 'data'", 3, (("'data' moved here", 1),)))

    def test_a_loop_may_not_come_back_to_a_moved_owner(self):
        for body in ("    for i in 0..2 { consume(move data) }",
                     "    for i in 0..2 { if total > 1 { consume(move data) continue } return }",
                     "    outer: for i in 0..2 { for j in 0..2 { consume(move data) break } }",
                     "    outer: for i in 0..2 { for j in 0..2 { consume(move data) continue outer } return }",
                     "    outer: for i in 0..2 { consume(move data) for data in [1]u8 {1} { continue outer } return }",
                     "    while pair(other, move data) { return }"):
            self.assertEqual(verdict(body), ("E160", "Cannot move outer owner 'data' inside a loop", 0, ()), body)

    def test_a_short_circuit_move_is_only_possible(self):
        for word in ("and", "or"):
            self.assertEqual(verdict(
                f"    if total > 1 {word} pair(other, move data) {{ total += 1 }}\n    if empty(data) {{ total += 1 }}"),
                ("E160", "Use of moved or possibly moved value 'data'", 1, (("'data' moved here", 0),)))

    def test_a_short_circuit_without_moves_changes_nothing(self):
        self.assertIsNone(verdict(
            "    if empty(data) and (empty(other) or total > 2) { total += 1 }\n"
            "    if both(empty(data), empty(other)) or empty(data) { consume(move data) } else { consume(move data) }\n"
            "    consume(move other)"))


class OperandLoans(unittest.TestCase):
    MESSAGE = "Cannot move 'data' while an earlier operand or destination still accesses it"

    def test_an_earlier_argument_blocks_the_move(self):
        self.assertEqual(verdict("    if pair(data, move data) { total += 1 }"), ("E160", self.MESSAGE, 0, ()))

    def test_an_outer_earlier_operand_blocks_a_nested_move(self):
        self.assertEqual(verdict("    if both(empty(data), pair(other, move data)) { total += 1 }"),
                         ("E160", self.MESSAGE, 0, ()))
        self.assertEqual(verdict("    if empty(data) == pair(other, move data) { total += 1 }"),
                         ("E160", self.MESSAGE, 0, ()))

    def test_a_loan_ends_with_its_call(self):
        self.assertIsNone(verdict(
            "    if both(empty(data), empty(other)) { total += 1 }\n"
            "    if pair(other, move data) { total += 1 }\n    consume(move other)"))

    def test_only_the_accessed_owner_is_protected(self):
        self.assertIsNone(verdict("    if both(empty(other), pair(other, move data)) { total += 1 }"))

    def test_a_later_operand_does_not_protect_an_earlier_move(self):
        self.assertEqual(verdict("    if both(pair(other, move data), empty(data)) { total += 1 }"),
                         ("E160", "Use of moved or possibly moved value 'data'", 0, (("'data' moved here", 0),)))

    def test_only_earlier_operands_enter_the_protection_stack(self):
        pushes = []

        class Stack(list):
            def append(self, item):
                pushes.append(item)
                super().append(item)

        param = Node("param", None, attrs={"type": Ty("i32"), "mutable": False})
        fn = Node("fn", None, attrs={"params": [param, param]})
        analysis = ownership.Ownership(ProgramIR(functions={"pair": fn}))
        analysis.protecting = Stack()
        first, second = Node("literal", None, 1), Node("literal", None, 2)
        unary = Node("prefix", None, "-", [first])
        binary = Node("binary", None, "+", [unary, second])
        call = Node("call", None, children=[Node("name", None, "pair"), binary, first])
        analysis.expr(Node("call", None, children=[Node("name", None, "intrinsic"), call, second]))
        self.assertEqual(pushes, [unary, binary, call])
        self.assertFalse(analysis.protecting)

    def test_a_protected_operand_is_resolved_once_across_distinct_moves(self):
        analysis = ownership.Ownership(ProgramIR())
        analysis.env["data"] = (Ty("buffer", Ty("u8")), True, False)
        operand = Node("name", None, "data")
        analysis.protecting.append(operand)
        with mock.patch.object(analysis, "roots", wraps=analysis.roots) as roots:
            self.assertFalse(analysis.protects("other"))
            self.assertTrue(analysis.protects("data"))
            roots.assert_called_once_with(operand)

    def test_several_moves_after_one_operand_resolve_it_once(self):
        calls = []
        real = ownership.Ownership.roots
        def roots(self, node):
            calls.append(node.kind)
            return real(self, node)
        with mock.patch.object(ownership.Ownership, "roots", roots):
            self.assertIsNone(verdict(
                "    if both(empty(data), both(pair(other, try buffer(u8, mut heap, 1)), pair(other, try buffer(u8, mut heap, 1)))) { total += 1 }\n"
                "    total += total * 2 + total / 3"))
            self.assertEqual(calls, [], "no move, so no operand is resolved")
            self.assertEqual(verdict("    if pair(data, move data) { total += 1 }")[1], self.MESSAGE)
            self.assertEqual(calls, ["name"])


class RememberedTypes(unittest.TestCase):
    def test_one_check_does_not_inform_the_next(self):
        owner = "type Pack { bytes: Buffer(u8) }\nfn take(pack: Pack) {}\n"
        plain = "type Pack { bytes: i32 }\nfn take(pack: Pack) {}\n"
        def run(declaration, body):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "program.crk"
                path.write_text('import "base:mem"\n' + declaration + "fn main() -> mem.Error!void {\n"
                                "    mut heap = system_allocator()\n" + body + "    return\n}\n")
                try: checked(path)
                except Fault as fault: return fault.diagnostic.code, fault.diagnostic.message
        twice = "    take(move pack)\n    take(move pack)\n"
        moved = ("E160", "Value 'pack' was already moved")
        self.assertEqual(run(owner, "    let pack = Pack { bytes: try buffer(u8, mut heap, 1) }\n" + twice), moved)
        self.assertIsNone(run(plain, "    let pack = Pack { bytes: 1 }\n" + twice))
        self.assertEqual(run(owner, "    let pack = Pack { bytes: try buffer(u8, mut heap, 1) }\n" + twice), moved)

    def test_the_affine_test_runs_once_per_type_in_a_check(self):
        seen = []
        real = ownership.affine
        def counted(ty, records):
            seen.append(ty)
            return real(ty, records)
        with mock.patch.object(ownership, "affine", counted):
            self.assertIsNone(verdict("    total += 1\n    total += 2\n    if empty(data) { total += 3 }\n    consume(move data)"))
        direct = [ty for ty in seen if str(ty) == "i32"]
        self.assertEqual(len(direct), 1, "i32 is decided once for the whole program")


if __name__ == "__main__":
    unittest.main()

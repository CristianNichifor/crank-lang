"""The range replay walks each function once and still rejects every forged proof."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Node
from crank_lang.ir import loop_verify, pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


SOURCE = """import "base:mem"

type Cell { row: u32, column: u32 }

fn weigh(cell: Cell) -> u32 {
    if cell.row > cell.column { return cell.row - cell.column } else { return cell.column }
}

fn plain(n: u32) -> u32 {
    let cell = Cell { row: n, column: 3 }
    mut total: u32 = weigh(cell)
    while total > 100 { total -= 100 }
    return total
}

fn grid(rows: u32, columns: u32) -> mem.Error!u32 {
    mut heap = system_allocator()
    mut cells = try buffer.reserve(Cell, mut heap, 16)
    mut total: u32 = 0
    for row in 0..rows {
        for column in 0..=columns {
            if column == 2 { continue }
            if total > 100 { total = 0 } else { total += row * column }
            if cells.len < 16 { try buffer.push(mut cells, Cell { row: row, column: column }) }
        }
    }
    for cell in cells { total += weigh(cell) }
    for extra in 2..rows { total += extra }
    return total
}

fn main() {
    print(plain(4))
    print(grid(3, 4) catch 0)
}
"""
PROOFS = ("range_step", "step_proof", "index_floor", "loop_index", "latched", "range_inclusive", "range_exit")
STAGE = "lowered IR structure"


def program():
    with TemporaryDirectory() as directory:
        path = Path(directory, "loops.crk")
        path.write_text(SOURCE)
        return checked(path)


def replay(fn):
    with pass_verify.verification("native"):
        loop_verify.ranges(fn, STAGE)


def range_loops(fn):
    """Each range scope with its loop, in source order. A continue latch is a scope without one."""
    return [(scope, scope.attrs["body"][-1]) for scope in pass_verify.nodes(fn.children)
            if scope.attrs.get("range_scope") and scope.attrs["body"][-1].kind == "while"]


def index_of(scope):
    return next(n for n in scope.attrs["body"] if n.attrs.get("loop_index")).attrs["binding"]


def name(node, binding):
    return Node("name", node.token, "forged", attrs={"binding": binding, "resolved": node.attrs.get("resolved")})


class RangeSurveyTests(unittest.TestCase):
    def setUp(self):
        self.ir = program()
        self.grid = self.ir.functions["grid"]
        self.plain = self.ir.functions["plain"]

    def rejected(self, fn, reason):
        with self.assertRaises(IRInvariantError) as caught:
            replay(fn)
        self.assertIn(f"{STAGE} [native], function {fn.value}: range induction: {reason}",
                      caught.exception.diagnostic.message)
        return caught.exception.node

    def test_survey_visits_the_nodes_of_the_shared_walk_in_its_order(self):
        kinds = set()
        for fn in self.ir.functions.values():
            with self.subTest(function=fn.value):
                expected = list(pass_verify.nodes(fn.children))
                order, named = loop_verify._survey(fn.children)
                self.assertEqual([id(n) for n in order], [id(n) for n in expected])
                self.assertEqual([id(n) for n in named],
                                 [id(n) for n in expected if any(k in n.attrs for k in (*PROOFS, "range_scope"))])
                kinds.update(n.kind for n in expected)
                kinds.update("fields" for n in expected if n.attrs.get("fields"))
                kinds.update("else" for n in expected if n.attrs.get("else"))
        # The fixture reaches the operand shapes the survey treats separately.
        self.assertLessEqual({"call", "fields", "else", "while", "if", "bind", "assign"}, kinds)
        self.assertEqual(len(range_loops(self.grid)), 3)

    def test_valid_functions_replay_and_are_left_unchanged(self):
        before = {fn.value: repr(fn.children) for fn in self.ir.functions.values()}
        for fn in self.ir.functions.values():
            replay(fn)
            replay(fn)
        self.assertEqual({fn.value: repr(fn.children) for fn in self.ir.functions.values()}, before)

    def test_one_walk_per_function_without_range_evidence(self):
        count = sum(1 for _ in pass_verify.nodes(self.plain.children))
        calls = 0

        def observe(frame, event, arg):
            nonlocal calls
            calls += event == "call"

        with pass_verify.verification("native"):
            previous = sys.getprofile()
            sys.setprofile(observe)
            try:
                loop_verify.ranges(self.plain, STAGE)
            finally:
                sys.setprofile(previous)
        # At most one Python frame per node; a second walk would double this.
        self.assertLess(calls, count)

    def test_forged_proof_anywhere_in_a_function_without_ranges_is_rejected(self):
        places = [n for n in pass_verify.nodes(self.plain.children)]
        nested = [n for n in places if n.kind in ("literal", "name", "member")]
        self.assertGreater(len(nested), 4)
        for key in PROOFS:
            for node in (places[0], nested[len(nested) // 2], places[-1]):
                with self.subTest(key=key, node=node.kind):
                    node.attrs[key] = True
                    self.assertIs(self.rejected(self.plain, "proof outside a range loop"), node)
                    del node.attrs[key]
        replay(self.plain)

    def test_first_forged_proof_in_walk_order_is_reported(self):
        places = list(pass_verify.nodes(self.plain.children))
        places[-1].attrs["step_proof"] = True
        places[3].attrs["range_exit"] = True
        self.assertIs(self.rejected(self.plain, "proof outside a range loop"), places[3])

    def test_false_markers_are_not_evidence(self):
        node = next(pass_verify.nodes(self.plain.children))
        node.attrs.update(loop_index=False, latched=False, range_scope=False)
        replay(self.plain)
        node.attrs["range_step"] = False
        self.assertIs(self.rejected(self.plain, "proof outside a range loop"), node)

    def test_proof_left_over_beside_valid_loops_is_rejected(self):
        scope, loop = range_loops(self.grid)[1]
        latch = loop.attrs["body"][0]
        self.assertIs(latch.attrs.get("latched"), True)
        stray = latch.attrs["body"][0]
        stray.attrs["step_proof"] = True
        self.assertIs(self.rejected(self.grid, "proof outside a range loop"), stray)

    def test_nested_loops_are_each_replayed(self):
        for position in range(3):
            with self.subTest(loop=position):
                fn = program().functions["grid"]
                step = range_loops(fn)[position][1].attrs["body"][-1]
                step.children[1].value = 2
                with self.assertRaises(IRInvariantError) as caught:
                    replay(fn)
                self.assertIn("range induction: expected a same-type unit increment",
                              caught.exception.diagnostic.message)
                self.assertIs(caught.exception.node, step)

    def test_outer_loop_failure_is_reported_before_an_inner_one(self):
        (_, outer), (_, inner) = range_loops(self.grid)[:2]
        inner.children[0].value = "<"
        outer.children[0].value = "<="
        self.assertIs(self.rejected(self.grid, "missing strict loop limit"), outer.children[0])

    def test_write_through_a_mutable_alias_invalidates_the_guard(self):
        for placement in ("alias first", "alias last"):
            for operation in ("mut", "move", "assign"):
                with self.subTest(placement=placement, operation=operation):
                    ir = program()
                    fn = ir.functions["grid"]
                    scope, loop = range_loops(fn)[1]
                    step = loop.attrs["body"][-1]
                    alias = Node("bind", step.token, "forged", [name(step, index_of(scope))],
                                 {"alias_mutable": True, "binding": "forged alias"})
                    # A second alias resolves through the first to the index.
                    again = Node("bind", step.token, "forged", [name(step, "forged alias")],
                                 {"alias_mutable": True, "binding": "forged again"})
                    place = name(step, "forged again")
                    if operation == "assign":
                        write = Node("assign", step.token, "=", [place, step.children[1]])
                    else:
                        write = Node("prefix", step.token, operation, [place])
                    replay(fn)
                    if placement == "alias first":
                        fn.children[:0] = [alias, again, write]
                    else:
                        fn.children[:0] = [write]
                        fn.children += [alias, again]
                    self.assertIs(self.rejected(fn, "another write or mutable loan invalidates the guard"), step)

    def test_alias_of_an_element_does_not_share_the_index(self):
        scope, loop = range_loops(self.grid)[1]
        step = loop.attrs["body"][-1]
        element = Node("index", step.token, None, [name(step, index_of(scope)), step.children[1]])
        alias = Node("bind", step.token, "forged", [element], {"alias_mutable": True, "binding": "forged alias"})
        write = Node("prefix", step.token, "mut", [name(step, "forged alias")])
        self.grid.children[:0] = [alias, write]
        replay(self.grid)

    def test_body_write_to_the_limit_through_an_alias_is_rejected(self):
        scope, loop = range_loops(self.grid)[0]
        limit = loop.children[0].children[1]
        self.assertEqual(limit.kind, "name")
        alias = Node("bind", limit.token, "forged", [name(limit, limit.attrs["binding"])],
                     {"alias_mutable": True, "binding": "forged alias"})
        write = Node("assign", limit.token, "=", [name(limit, "forged alias"), limit])
        self.grid.children.append(alias)
        _, inner = range_loops(self.grid)[1]
        inner.attrs["body"][0].attrs["body"].insert(0, write)
        self.assertIs(self.rejected(self.grid, "loop body can change the range limit"), write)

    def test_conditional_range_scope_is_rejected(self):
        for position in range(3):
            with self.subTest(loop=position):
                fn = program().functions["grid"]
                scope, _ = range_loops(fn)[position]
                scope.children[0].value = False
                with self.assertRaises(IRInvariantError) as caught:
                    replay(fn)
                self.assertIn("range induction: range scope must execute unconditionally",
                              caught.exception.diagnostic.message)
                self.assertIs(caught.exception.node, scope)

    def test_owner_in_a_body_that_always_leaves_keeps_the_step_last(self):
        path = Path(__file__).resolve().parent / "pass" / "range-loop-owner-return.crk"
        with pass_verify.verification("both"):
            checked(path)

    def test_conditional_continue_latch_is_rejected(self):
        scope, loop = range_loops(self.grid)[1]
        latch = loop.attrs["body"][0]
        latch.children[0].value = False
        self.assertIs(self.rejected(self.grid, "invalid continue target"), latch)


if __name__ == "__main__":
    unittest.main()

"""One provenance accumulation per aggregate, with unchanged roots and diagnostics."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, Node, Ty
from crank_lang.semantics import arena_provenance as arena
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
BUFFER = Ty("buffer", Ty("u8"))


class Repeated(arena.ArenaProvenance):
    """The original prefix-and-join walk for each aggregate field."""
    def _expr(self, node, arena_operand=False, constructor=False):
        if node.kind not in ("record", "array"):
            return super()._expr(node, arena_operand, constructor)
        ty, pv = node.attrs["resolved"], {}
        if node.kind == "record":
            fields = {f.value: f.attrs["type"] for f in self.ir.records[ty.name].children}
            for name, child in node.attrs["fields"].items():
                hosted = fields[name] == Ty("Arena")
                if hosted and self.enforce and not self.fresh_hosted(child):
                    arena.fail(child, "Arena fields require fresh hosted storage")
                value = self.adapt(self.expr(child, constructor=hosted), child.attrs["resolved"], fields[name])
                pv = arena.joined(pv, arena.prefix(value.pv, ("field", name)))
        else:
            for child in node.children:
                value = self.adapt(self.expr(child), child.attrs["resolved"], ty.elem)
                pv = arena.joined(pv, arena.prefix(value.pv, arena.ELEMENT))
        return self.observe(arena.Value(pv))


def analysis(cls):
    fields = [Node("field", None, f"v{i}", attrs={"type": BUFFER}) for i in range(64)]
    ir = SimpleNamespace(records={"Row": Node("type", None, "Row", fields)}, functions={}, binding_info={})
    check = cls(ir)
    check.aliases, check.read, check.tick = {}, {}, 1
    check.defer_mode, check.found = True, arena.Summary()
    check.values = {i: arena.Value({arena.SLAB: frozenset({arena.Atom("input", i)}),
                                    ("unused",): frozenset()}) for i in range(len(fields))}
    return check


class AggregateWalkTests(unittest.TestCase):
    def test_records_and_arrays_keep_every_root_without_rejoining_earlier_values(self):
        items = [Node("name", None, f"v{i}", attrs={"resolved": BUFFER, "binding": i}) for i in range(64)]
        record = Node("record", None, attrs={"resolved": Ty("Row"), "fields": {n.value: n for n in reversed(items)}})
        array = Node("array", None, children=items, attrs={"resolved": Ty("array", BUFFER, 64)})
        for expr in (record, array):
            with self.subTest(kind=expr.kind):
                old, new = analysis(Repeated), analysis(arena.ArenaProvenance)
                with patch.object(arena, "joined", wraps=arena.joined) as join:
                    expected = old.expr(expr)
                    visits = sum(len(atoms) for call in join.call_args_list for atoms in call.args[0].values())
                    self.assertEqual(visits, 2016)
                    join.reset_mock()
                    actual = new.expr(expr)
                    self.assertEqual(join.call_count, 0)
                self.assertEqual(actual, expected)
                self.assertEqual(list(actual.pv), list(expected.pv))
                self.assertTrue(all(type(atoms) is frozenset for atoms in actual.pv.values()))
                self.assertEqual(new.read, old.read)
                self.assertEqual(new.found.deferred, old.found.deferred)
                self.assertEqual(len(new.found.deferred), 64)

    def test_empty_scalar_results_need_no_per_operand_values(self):
        check = analysis(arena.ArenaProvenance)
        items = [Node("literal", None, i, attrs={"resolved": Ty("i32")}) for i in range(64)]
        with patch.object(arena, "Value", wraps=arena.Value) as made:
            for item in items:
                self.assertFalse(check.expr(item).pv)
            self.assertEqual(made.call_count, 0)

    def test_repeated_literals_scan_declaration_once_per_analysis(self):
        class Counted(list):
            visits = 0

            def __iter__(self):
                self.visits += 1
                return super().__iter__()

        items = [Node("name", None, f"v{i}", attrs={"resolved": BUFFER, "binding": i}) for i in range(64)]
        record = Node("record", None, attrs={"resolved": Ty("Row"), "fields": {n.value: n for n in items}})
        for _ in range(2):
            check = analysis(arena.ArenaProvenance)
            row = check.ir.records["Row"]
            row.children = Counted(row.children)
            for _ in range(4):
                self.assertEqual(len(check.expr(record).pv), 64)
            self.assertEqual(row.children.visits, 1)

    def test_ir_and_fault_match_repeated_walk(self):
        def answer(path):
            try:
                ir = checked(path)
                return ir.dump(), ir.binding_info
            except Fault as fault:
                d = fault.diagnostic
                return d.code, d.message, d.token, d.hint, d.notes

        for fixture in ("examples/owning-rows.crk", "tests/reject/arena-escape.crk"):
            with self.subTest(fixture=fixture):
                with patch.object(arena, "ArenaProvenance", Repeated):
                    expected = answer(ROOT / fixture)
                if "reject" in fixture:
                    self.assertEqual(expected[0], "E172")
                else:
                    self.assertIsInstance(expected[0], dict)
                self.assertEqual(answer(ROOT / fixture), expected)

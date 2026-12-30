"""One analysis can share type facts while preserving provenance paths and errors."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.semantics import arena_provenance as arena


class Fields(list):
    visits = 0

    def __iter__(self):
        self.visits += 1
        return super().__iter__()


def record(*types, kind="type"):
    return SimpleNamespace(kind=kind, attrs={}, children=Fields(
        SimpleNamespace(value=f"f{i}", attrs={"type": ty}) for i, ty in enumerate(types)))


class ArenaDeclarationReuseTests(unittest.TestCase):
    def test_analysis_shares_completed_searches_among_field_types(self):
        names = [f"R{i}" for i in range(64)]
        records = {name: record(Ty(child)) for name, child in zip(names, names[1:])}
        records[names[-1]] = record(Ty("bool"))
        for name in names[1:]:
            self.assertFalse(arena.contains_arena(Ty(name), records))
        self.assertEqual(sum(r.children.visits for r in records.values()), 2016)
        for r in records.values(): r.children.visits = 0
        ir = SimpleNamespace(records=records, functions={}, binding_info={}, analysis_stats={})
        arena.ArenaProvenance(ir).run()
        # The outer declaration loop plus one expansion per nested record.
        self.assertEqual(sum(r.children.visits for r in records.values()), 64 + 63)

    def test_a_partial_search_never_decides_an_unfinished_sibling(self):
        for leaf in (Ty("Arena"), Ty("u8")):
            records = {"A": record(leaf, Ty("B"), Ty("Plain")), "B": record(Ty("A")),
                       "Plain": record(Ty("u8"))}
            known = {}
            for ty in (Ty("A"), Ty("Plain"), Ty("B"), Ty("slice", Ty("B")),
                       Ty("fn", args=(Ty("Plain"), Ty("A")))):
                self.assertEqual(arena.contains_arena(ty, records, known=known),
                                 arena.contains_arena(ty, records))

    def test_shape_reads_each_declaration_once_and_keeps_both_paths(self):
        records = {"Box": record(Ty("buffer", Ty("u8")), kind="enum"),
                   "Pair": record(Ty("Box"), Ty("Box"))}
        ir = SimpleNamespace(records=records, functions={}, binding_info={})
        analysis = arena.ArenaProvenance(ir)
        expected = tuple(("field", name, "variant", 1, "slab") for name in ("f0", "f1"))
        for _ in range(2):
            self.assertEqual(analysis.shape(Ty("Pair"), None), expected)
        self.assertEqual([r.children.visits for r in records.values()], [1, 1])

    def test_work_budget_still_charges_both_visits(self):
        records = {f"R{i}": record(Ty(f"R{i+1}")) for i in range(4)}
        ir = SimpleNamespace(records=records, functions={}, binding_info={})
        site = SimpleNamespace(token=SimpleNamespace(made_at=None))
        with patch.object(arena, "MAX_PATHS", 2), self.assertRaises(Fault) as failed:
            arena.ArenaProvenance(ir).shape(Ty("R0"), site)
        self.assertEqual(failed.exception.diagnostic.code, "E183")
        self.assertIs(failed.exception.diagnostic.token, site.token)

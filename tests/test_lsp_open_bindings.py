"""One module check can share a binding's target and hover across reads."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.tooling import lsp_index
from crank_lang.tooling.lsp_index import _Sink
from crank_lang.tooling.lsp_server import SymbolIndex
from crank_lang.tooling.lsp_store import Superseded


def token(start, file="main"):
    return Token("id", "x", start, start + 1, 1, start + 1, file)


class OpenBindings(unittest.TestCase):
    def setUp(self):
        sources = {"main": "x x x x", "dep": "x"}
        self.index = SymbolIndex(sources)
        self.sink = _Sink(sources, "main", frozenset())
        self.binding = Node("bind", token(0), "x")
        self.ty = Ty("i32")

    def test_one_target_lookup_and_label_for_all_reads(self):
        def read(index):
            index.definition(self.binding.token, "x", self.ty)
            for offset in (2, 4, 6):
                index.reference(token(offset), "x", self.binding, self.ty)

        read(self.index)
        with (self.sink.checking(None),
              patch.object(self.sink, "site", wraps=self.sink.site) as site,
              patch.object(lsp_index, "spell", wraps=lsp_index.spell) as spell):
            read(self.sink)
            self.assertEqual([call.args[0].start for call in site.call_args_list], [0, 2, 4, 6])
            self.assertEqual(spell.call_count, 1)
        self.assertEqual(self.sink.occurrences, self.index.occurrences)
        self.assertIsNone(self.sink._bindings)

    def test_same_token_can_have_several_types_and_targets(self):
        field = Node("field", token(0, "dep"), "x")
        other = Ty("bool")
        with self.sink.checking(None):
            for index in (self.index, self.sink):
                index.definition(self.binding.token, "x", self.ty)
                index.reference(token(2), "x", field, self.ty)
                index.reference(token(2), "x", field, other)
                index.reference(token(4), "x", self.binding, other)
                index.reference(token(6), "x", self.binding, self.ty)
        self.assertEqual(self.sink.occurrences, self.index.occurrences)

    def test_ref_display_depends_on_write_access(self):
        ty = Ty("ref", self.ty)
        with self.sink.checking(None):
            for index in (self.index, self.sink):
                self.binding.attrs["writable_result"] = False
                index.definition(self.binding.token, "x", ty)
                index.reference(token(2), "x", self.binding, ty)
                self.binding.attrs["writable_result"] = True
                index.reference(token(4), "x", self.binding, ty)
        self.assertEqual(self.sink.occurrences, self.index.occurrences)
        self.assertNotEqual(self.sink.occurrences["main"][1][2], self.sink.occurrences["main"][2][2])

    def test_cancelled_check_discards_targets_before_source_replacement(self):
        stop = False
        with self.assertRaises(Superseded), self.sink.checking(lambda: stop):
            self.sink.definition(self.binding.token, "x", self.ty)
            stop = True
            self.sink.reference(token(2), "x", self.binding, self.ty)
        self.assertIsNone(self.sink._bindings)
        self.sink.sources = {"main": "  x x"}
        with self.sink.checking(None):
            self.sink.reference(token(4), "x", self.binding, self.ty)
        self.assertEqual(self.sink.occurrences["main"][-1][-1], ("main", 2, 3))

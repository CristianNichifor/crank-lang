"""One display per checked declaration, with independent use locations."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.tooling import lsp_server
from crank_lang.tooling.lsp_index import _Sink
from crank_lang.tooling.lsp_store import Superseded


def token(name, start, file="main"):
    return Token("id", name, start, start + len(name), 1, start + 1, file)


class BodyHoverTests(unittest.TestCase):
    def setUp(self):
        self.sources = {"main": "x: T\nf() -> T\n" + "T f " * 64, "dep": "T f"}
        self.index = lsp_server.SymbolIndex(self.sources)
        self.sink = _Sink(self.sources, "main", frozenset())
        self.field = Node("field", token("x", 0), "x", attrs={"type": Ty("i32")})
        self.record = Node("type", token("T", 0, "dep"), "T", [self.field])
        self.fn = Node("fn", token("f", 2, "dep"), "f", attrs={"return": Ty("T")})

    def test_share_across_calls_constructions_and_annotations(self):
        def read(index):
            index.annotation(token("x", 0), "x", [self.record])
            index.return_annotation(token("f", 5), "f", [self.record])
            for start in range(self.sources["main"].index("T f"), len(self.sources["main"]), 4):
                index.reference(token("T", start), "T", self.record, None)
                index.reference(token("f", start + 2), "f", self.fn, None)

        with patch.object(lsp_server, "_outline", wraps=lsp_server._outline) as outline, \
             patch.object(lsp_server, "signature", wraps=lsp_server.signature) as signature:
            read(self.index)
            self.assertEqual((outline.call_count, signature.call_count), (66, 64))
            outline.reset_mock()
            signature.reset_mock()
            with self.sink.checking(None), patch.object(self.sink, "site", wraps=self.sink.site) as site:
                self.sink.bodies()
                read(self.sink)
            lookups = [call.args[1] for call in site.call_args_list if call.args[0].file == "dep"]
            self.assertEqual(lookups, ["T", "f"])
            self.assertIsNone(self.sink._targets)
            self.assertEqual((outline.call_count, signature.call_count), (1, 1))
        self.assertEqual(self.index.occurrences, self.sink.occurrences)
        self.assertIsNone(self.sink._body_hovers)

    def test_changed_header_and_same_site_specializations(self):
        other = Node("fn", self.fn.token, "f", attrs={"return": Ty("u8")})
        with self.sink.checking(None):
            for index in (self.index, self.sink):
                index.annotation(token("x", 0), "x", [self.record])
            self.field.attrs["type"] = Ty("u32")
            for index in (self.index, self.sink):
                index.bodies()
                index.annotation(token("x", 0), "x", [self.record])
                for decl in (self.fn, other, self.fn):
                    index.reference(token("f", 5), "f", decl, None)
        self.assertEqual(self.index.occurrences, self.sink.occurrences)
        labels = [r[2] for r in self.sink.occurrences["main"]]
        self.assertNotEqual(labels[0], labels[1])
        self.assertNotEqual(labels[2], labels[3])

    def test_cancellation_releases_nodes_and_next_check_sees_new_signature(self):
        stop = False
        with self.assertRaises(Superseded), self.sink.checking(lambda: stop):
            self.sink.bodies()
            self.sink.reference(token("f", 5), "f", self.fn, None)
            stop = True
            self.sink.reference(token("f", 5), "f", self.fn, None)
        self.assertIsNone(self.sink._body_hovers)
        self.assertIsNone(self.sink._targets)
        self.sink.sources = dict(self.sources, dep="T   f")
        self.fn.attrs["return"] = Ty("u8")
        with self.sink.checking(None):
            self.sink.bodies()
            self.sink.reference(token("f", 5), "f", self.fn, None)
        self.assertEqual(self.sink.occurrences["main"][-1][2:], ("fn f() -> u8", ("dep", 4, 5)))

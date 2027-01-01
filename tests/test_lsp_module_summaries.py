"""One checked host graph serves both the editor and its importers."""
from io import BytesIO
import platform
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import weakref

from crank_lang.incremental import module_unit
from crank_lang.ir.descriptor_flow import _descriptor_flow
from crank_lang.semantics import host_uses
from crank_lang.tooling.lsp_server import Server


MAIN = '''import "core:bytes"
import "project:worker"
fn main() { print(worker.first(view("ok")).len) }
'''
WORKER = '''pub fn keep(data: []u8) -> []u8 { return data }
pub fn first(data: []u8) -> []u8 { return keep(data) }
'''


class ModuleSummaries(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        (root / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
        self.main, self.worker = root / "main.crk", root / "worker.crk"
        self.main.write_text(MAIN)
        self.worker.write_text(WORKER)
        self.position = {"textDocument": {"uri": self.main.as_uri()},
                         "position": {"line": 2, "character": MAIN.splitlines()[2].index("first")}}

    def open(self, limit, text=WORKER):
        server = Server(BytesIO(), stores=limit)
        for path, source in ((self.main, MAIN), (self.worker, text)):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": path.as_uri(), "text": source}}})
        return server

    @unittest.skipUnless(platform.python_implementation() == "CPython", "requires reference counting")
    def test_flow_releases_the_visitor_without_cyclic_collection(self):
        def visit(stmt, state): pass
        held = weakref.ref(visit)
        _descriptor_flow([], (), visit)
        del visit
        self.assertIsNone(held())

    def test_graph_walks_and_results_match_independent_queries(self):
        active, quiet = [], []

        def observe(graph, bundled, *, exported):
            with patch.object(graph, "charged", wraps=graph.charged) as charge:
                calls, facts = host_uses.module_calls(graph, bundled, exported=exported)
            queried = [call.args[0][0] for call in charge.call_args_list]
            self.assertEqual(len(queried), len(set(queried)))
            if any(graph.direct(name)[0] for name in graph.ir.functions):
                active.extend(queried)
            else:
                self.assertFalse(queried)
                quiet.extend(exported)
            libraries = host_uses.Libraries({}, bundled)
            self.assertEqual(facts, {name: tuple(graph.charged([name])) for name in exported})
            expected = {}
            for name in graph.ir.functions:
                if name in graph.ir.imported: continue
                file = host_uses.answering_file(graph, name, libraries)
                uses = () if file is None else tuple(graph.charged([name]))
                expected[name] = file, uses, tuple(dict.fromkeys(edge.target for edge in graph.direct(name)[1]))
            self.assertEqual(calls, expected)
            return calls, facts

        with patch.object(module_unit, "module_calls", observe):
            server = self.open(2)
        self.assertTrue(active)
        self.assertTrue(quiet)
        self.assertIn(str(self.main), server.stores.held)
        self.assertFalse(any(server.published[str(self.main)].values()))

    def test_navigation_and_undo_after_imported_effect_changes(self):
        server = self.open(2)
        for text in (None, WORKER.replace("return data", "unsafe { print(1) } return data"), WORKER):
            if text is not None:
                server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": self.worker.as_uri()}, "contentChanges": [{"text": text}]}})
            fresh = self.open(0, text or WORKER)
            self.assertEqual(server.published, fresh.published)
            self.assertEqual(server.references(self.position), fresh.references(self.position))
            self.assertEqual(server.definition(self.position), fresh.definition(self.position))
            if text and text != WORKER:
                codes = {d["code"] for group in server.published[str(self.main)].values() for d in group}
                self.assertIn("E410", codes)
            else:
                self.assertEqual(server.definition(self.position)[0]["uri"], self.worker.as_uri())
                self.assertFalse(any(server.published[str(self.main)].values()))

    def test_open_projects_slices_without_loading_audit_replay(self):
        with patch.dict(sys.modules, {"crank_lang.ir.origin_verify": None}):
            server = self.open(2)
        store = server.stores.held[str(self.main)][0]
        self.assertTrue(any(facts.projections for facts in store.modules[self.worker].imported.values()))

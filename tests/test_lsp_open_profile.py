"""Mocked attribution of the two cold didOpen notifications. No server runs."""
from itertools import count
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.tooling import lsp_server
from crank_lang.tooling.lsp_index import IndexStore
from tools.bench import profile_lsp_cold as cold


def opening(path):
    return {"method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": lsp_server.uri_from_path(path)}}}


class OpenProfile(unittest.TestCase):
    def trace(self):
        root = Path.cwd() / "formatter"

        def handle(server, message):
            cold.BufferStore._start(None)
            cold.BufferStore._check(None, root / "main.crk")
            return "answer"

        def idle(server, inbox):
            IndexStore.index(None)
            lsp_server.gc.collect()

        with (patch.object(lsp_server.Server, "handle", handle), patch.object(lsp_server, "_idle", idle),
              patch.object(cold.BufferStore, "_start", lambda *_: None),
              patch.object(cold.BufferStore, "_check", lambda *_: None),
              patch.object(IndexStore, "index", lambda *_: IndexStore._recheck(None)),
              patch.object(IndexStore, "_recheck", lambda *_: None),
              patch.object(lsp_server.gc, "collect", return_value=0),
              patch.object(cold, "perf_counter_ns", side_effect=count(0, 10**6))):
            with cold.trace_opens(root) as opens:
                for message in ({"method": "initialized"}, opening(root / "main.crk"),
                                opening(root / "options.crk"), {"method": "textDocument/didChange"}):
                    self.assertEqual(lsp_server.Server.handle(None, message), "answer")
                    lsp_server._idle(None, None)
            self.assertIs(lsp_server.Server.handle, handle)
            self.assertIs(lsp_server._idle, idle)
        return opens

    def test_each_opening_has_exclusive_phases_by_method(self):
        opens = self.trace()
        self.assertEqual([row["document"] for row in opens], ["main.crk", "options.crk"])
        for row in opens:
            self.assertEqual(row["notification"], {"total_ms": 5, "phases": {
                "discovery": {"BufferStore._start": {"calls": 1, "ms": 1}},
                "module checks": {"BufferStore._check": {"calls": 1, "ms": 1}},
                "other": {"Server.handle": {"calls": 1, "ms": 3}}}})
            self.assertEqual(row["idle"], {"total_ms": 7, "phases": {
                "indexing": {"IndexStore._recheck": {"calls": 1, "ms": 1},
                             "IndexStore.index": {"calls": 1, "ms": 2}},
                "gc": {"gc.collect": {"calls": 1, "ms": 1}},
                "other": {"_idle": {"calls": 1, "ms": 3}}}})

    def test_breakdown_reports_both_openings_without_double_counting(self):
        query = {"analysis": {"outside_workspace": {"ms": 0}, "workspace": {"ms": 0}},
                 "module_analysis": {"ms": 0}, "workspace_scan_ms": 0, "lookup_ms": 0}
        report = {"edit": {"entry_ms": {}, "total_ms": 0}, "definition": query, "references": query,
                  "stdio": {"opens": self.trace()}}
        rows = dict(cold.breakdown(report))
        self.assertEqual(rows["Open 1 (stdio) — main.crk — notification — discovery"], 1)
        self.assertEqual(rows["Open 2 (stdio) — options.crk — idle — indexing"], 3)
        self.assertEqual(sum(rows.values()), 2 * (5 + 7))

    def test_discovery_only_attributes_work_inside_the_initial_walk(self):
        from crank_lang.frontend import frontend
        root = Path.cwd() / "formatter"
        lex = frontend.lex

        def handle(server, message):
            cold.BufferStore._start(None)
            cold.BufferStore._check(None, root / "main.crk")
            frontend.lex("")  # Outside discovery and module checks.

        def discover(store):
            cold.BufferStore._text(None)
            frontend.lex("")
            frontend.Parser.program(None)
            cold.BufferStore._follow(None)

        def check(store, path):
            frontend.lex("")  # An implicit dependency inside a check.

        with (patch.object(lsp_server.Server, "handle", handle),
              patch.object(cold.BufferStore, "_start", discover),
              patch.object(cold.BufferStore, "_text", lambda *_: None),
              patch.object(cold.BufferStore, "_follow", lambda *_: None),
              patch.object(cold.BufferStore, "_check", check),
              patch.object(frontend, "lex", lambda *_: None),
              patch.object(frontend.Parser, "program", lambda *_: None),
              patch.object(cold, "perf_counter_ns", side_effect=count(0, 10**6)),
              cold.trace_opens(root) as opens):
            lsp_server.Server.handle(None, opening(root / "main.crk"))
        self.assertIs(frontend.lex, lex)
        row = opens[0]["notification"]
        methods = row["phases"]["discovery"]
        self.assertEqual(methods["BufferStore._start"], {"calls": 1, "ms": 5})
        for name in ("BufferStore._text", "BufferStore._follow", frontend.__name__ + ".lex", "Parser.program"):
            self.assertEqual(methods[name], {"calls": 1, "ms": 1})
        self.assertEqual(row["phases"]["module checks"]["BufferStore._check"]["ms"], 1)
        self.assertEqual(row["total_ms"], 13)
        self.assertEqual(sum(call["ms"] for phase in row["phases"].values() for call in phase.values()), 13)

    def test_capture_excludes_nested_compiler_work_and_resolution_excludes_traits(self):
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.incremental.module_unit import ModuleUnit
        from crank_lang.tooling import lsp_index
        root = Path.cwd() / "formatter"

        def check(store, path):
            ModuleUnit.discover(None)
            lsp_index._ReferenceUnit.check(None)

        def capture(unit):
            ModuleUnit.check(None)
            lsp_index._detach_headers(lsp_index._Sink.forms(None))

        with (patch.object(lsp_server.Server, "handle", lambda *_: cold.BufferStore._check(None, root / "main.crk")),
              patch.object(cold.BufferStore, "_check", check),
              patch.object(ModuleUnit, "discover", lambda *_: ModuleLoader.visit(None)),
              patch.object(ModuleLoader, "visit", lambda *_: ModuleLoader._resolve_traits(None)),
              patch.object(ModuleLoader, "_resolve_traits", lambda *_: None),
              patch.object(lsp_index._ReferenceUnit, "check", capture),
              patch.object(ModuleUnit, "check", lambda *_: lsp_index._Sink.declared(None)),
              patch.object(lsp_index._Sink, "declared", lambda *_: None),
              patch.object(lsp_index._Sink, "forms", lambda *_: None),
              patch.object(lsp_index, "_detach_headers", lambda *_: None),
              patch.object(cold, "perf_counter_ns", side_effect=count(0, 10**6)),
              cold.trace_opens(root) as opens):
            lsp_server.Server.handle(None, opening(root / "main.crk"))
        row = opens[0]["checks"]["notification"]
        self.assertEqual(row["details"], {
            "load": {"resolve module": 2, "resolve traits": 1, "other": 2},
            "check": {"early headers": 1, "other": 2},
            "capture": {"project headers": 1, "detach headers": 1, "other": 4}})
        self.assertEqual(row["subphases"], {"load": 5, "check": 3, "capture": 6, "other": 3})
        self.assertEqual(sum(row["subphases"].values()), row["ms"])

    def test_a_static_index_hook_keeps_its_arguments(self):
        class Server(lsp_server.Server):
            def __init__(self): pass

        with (patch.object(lsp_server.Server, "_index_declarations", staticmethod(lambda *args: args)),
              cold.trace_opens(Path.cwd() / "formatter")):
            self.assertEqual(Server()._index_declarations("program", "index"), ("program", "index"))


if __name__ == "__main__":
    unittest.main()

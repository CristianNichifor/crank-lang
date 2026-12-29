"""Workspace references share dependency reads within a request."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

from crank_lang.tooling.lsp_server import OverlayLoader, Server


class WorkspaceLookupTests(unittest.TestCase):
    def test_dependency_discovery_omits_bodies_only_for_unrelated_graphs(self):
        from crank_lang.tooling.lsp_store import DiscoveryCache
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            main, worker, other, bridge = (root / f"{name}.crk" for name in ("main", "worker", "other", "bridge"))
            worker.write_text("pub fn value() -> i32 { return 7 }\n")
            other.write_text("pub fn value() -> i32 { return 8 }\n")
            bridge.write_text("import worker.{value}\npub fn read() -> i32 { return value() }\n")
            main.write_text('import "project:worker"\nimport "project:other"\n'
                            'fn main() { print(worker.value() + other.value()) }\n')
            server = Server(io.BytesIO(), stores=0)
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": main.as_uri(), "text": main.read_text()}}})
            query = {"textDocument": {"uri": main.as_uri()}, "position": {"line": 2, "character": 26}}
            seen = []
            parse = DiscoveryCache.parse

            def observe(cache, path, source):
                tree = parse(cache, path, source)
                if Path(path) == other:
                    seen.append([node.children for node in tree.children if node.kind == "fn"])
                return tree

            with patch.object(DiscoveryCache, "parse", observe):
                locations = server.references(query)
            self.assertEqual(seen, [[[]]])
            self.assertNotIn(other.as_uri(), {item["uri"] for item in locations})
            self.assertIsNone(server.scanned[str(other)].program)
            # A different entry can reach the same provider indirectly.
            # Header discovery must never check a program stripped of bodies.
            client = root / "client.crk"
            client.write_text('import "project:bridge"\nfn use_value() -> i32 { return bridge.read() }\n')
            server.parse_cache.preflight(client, client.read_text())
            checked = server._analyse(str(client), server.documents, remember=False, scan_workspace=True,
                                      required_source=str(worker), scan_sources={str(client): client.read_text()})
            self.assertTrue(checked.loaded)
            self.assertTrue(any(node.kind == "fn" and node.token.file == str(client) and node.children
                                for node in checked.program.children))

    def test_discovery_only_excludes_absent_provider_until_query_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            first, second = root / "first.crk", root / "second.crk"
            client = root / "client.crk"
            client.write_text("import second.{value}\nfn main() { print(value()) }\n")
            source = "pub fn value() -> i32 { return 7 }\n"

            for file in (first, second): file.write_text(source)

            def start():
                server = Server(io.BytesIO())
                for file in (first, second):
                    document = {"uri": file.as_uri(), "text": source}
                    server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
                return server

            def query(file):
                return {"textDocument": {"uri": file.as_uri()}, "position": {"line": 0, "character": 9}}

            server = start()
            with patch.object(OverlayLoader, "check", side_effect=AssertionError("unrelated entry checked")):
                refs = server.references(query(first))
                self.assertEqual([item["uri"] for item in refs], [first.as_uri()])
                with patch.object(OverlayLoader, "discover", side_effect=AssertionError("repeated discovery")):
                    self.assertEqual(server.references(query(first)), refs)

            expected = start().references(query(second))
            self.assertEqual({item["uri"] for item in expected}, {second.as_uri(), client.as_uri()})
            self.assertEqual(server.references(query(second)), expected)

    def test_reference_filter_skips_larger_identifiers_before_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            declaration, caller = root / "decl.crk", root / "caller.crk"
            declaration.write_text("pub fn parse() -> i32 { return 7 }\n")
            for name in ("parser", "reparse", "parse2", "parse_file"):
                (root / f"{name}.crk").write_text(f"fn {name}() {{}}\n")
            server = Server(io.BytesIO())
            document = {"uri": declaration.as_uri(), "text": declaration.read_text()}
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
            params = {"textDocument": document, "position": {"line": 0, "character": 9}}
            previous = server.output.getvalue()

            def files():
                return {item["uri"] for item in server.references(params)}

            discovered = []
            discover = OverlayLoader.discover

            def record(loader, entry):
                discovered.append(entry)
                return discover(loader, entry)

            with patch.object(OverlayLoader, "discover", record):
                self.assertEqual(files(), {declaration.as_uri()})
                self.assertEqual(discovered, [])
                # The first spelling is part of a longer name. A later real
                # reference still requires discovery, including after edits.
                source = 'import "project:decl"\nfn parser() { print(decl.parse()) }\n'
                caller.write_text(source)
                self.assertEqual(files(), {declaration.as_uri(), caller.as_uri()})
                caller.write_text("fn parser() {}\n")
                self.assertEqual(files(), {declaration.as_uri()})
                caller.write_text("\n" + source)
                self.assertEqual(files(), {declaration.as_uri(), caller.as_uri()})
                self.assertEqual(discovered, [str(caller), str(caller)])
            self.assertEqual(server.output.getvalue(), previous)

    def test_candidate_filter_keeps_shared_dependency_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            declaration = root / "decl.crk"
            source = "pub fn value() -> i32 { return 7 }\n"
            declaration.write_text(source)
            dependency = root / "b_shared.crk"
            dependency.write_text("pub fn delta() -> i32 { return 1 }\n")
            importers = [root / name for name in ("a_client.crk", "c_client.crk")]
            for importer in importers:
                importer.write_text("import decl.{value}\nimport b_shared.{delta}\n"
                                    "fn main() { print(value() + delta()) }\n")

            server = Server(io.BytesIO())
            document = {"uri": declaration.as_uri(), "text": source}
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
            params = {"textDocument": document, "position": {"line": 0, "character": 9}}
            expected = server.references(params)
            self.assertEqual({ref["uri"] for ref in expected},
                             {file.as_uri() for file in (declaration, *importers)})

            with patch.object(server, "text_of", wraps=server.text_of) as read:
                self.assertEqual(server.references(params), expected)
                self.assertEqual(read.call_args_list.count(call(str(dependency))), 1)

            dependency.write_text("pub fn delta(\n")
            self.assertEqual({ref["uri"] for ref in server.references(params)}, {declaration.as_uri()})

    def test_workspace_rename_checks_importer_once_with_symlink_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            declaration = root / "decl.crk"
            source = "pub fn value() -> i32 { return 7 }\n"
            declaration.write_text(source)
            importer = root / "client.crk"
            importer.write_text("import decl.{value}\nfn main() { print(value()) }\n")
            alias = root / "alias.crk"
            try:
                alias.symlink_to(importer)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"cannot create a symlink: {error}")

            server = Server(io.BytesIO())
            document = {"uri": declaration.as_uri(), "text": source}
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": document}})
            params = {"textDocument": document, "position": {"line": 0, "character": 9}, "newName": "number"}
            with patch.object(server, "analyse_overlay", wraps=server.analyse_overlay) as analyse:
                edits = server.rename(params)["changes"]
                self.assertEqual(set(edits), {declaration.as_uri(), importer.as_uri()})
                self.assertEqual([held.args[0] for held in analyse.call_args_list],
                                 [str(declaration), str(importer)])

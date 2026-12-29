"""First workspace references can rule out unrelated checked subgraphs."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import OverlayLoader, Server


class ReferenceGraphTests(unittest.TestCase):
    def test_skip_unrelated_dependencies_only_while_edges_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            main, worker, other, client = (root / f"{name}.crk" for name in ("main", "worker", "other", "client"))
            worker.write_text("pub fn value() -> i32 { return 7 }\n")
            other.write_text("pub fn value() -> i32 { return 8 }\n")
            client.write_text("import other.{value}\npub fn read() -> i32 { return value() }\n")
            main.write_text('import "project:worker"\nimport "project:client"\n'
                            'fn main() { print(worker.value() + client.read()) }\n')
            query = {"textDocument": {"uri": main.as_uri()}, "position": {"line": 2, "character": 26}}

            def start(stores):
                server = Server(io.BytesIO(), stores=stores)
                server.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {"uri": main.as_uri(), "text": main.read_text()}}})
                return server

            def scan(server):
                seen = []
                discover = OverlayLoader.discover

                def record(loader, entry):
                    seen.append(Path(entry))
                    return discover(loader, entry)

                with patch.object(OverlayLoader, "discover", record):
                    return server.references(query), seen

            expected, baseline = scan(start(0))
            server = start(4)
            actual, optimized = scan(server)
            self.assertEqual(actual, expected)
            self.assertIn(client, baseline)
            self.assertNotIn(client, optimized)
            self.assertLess(len(optimized), len(baseline))

            # The incremental module check also records its own imports.
            edited = start(4)
            edited.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": main.as_uri(), "version": 2},
                "contentChanges": [{"text": main.read_text().replace("client.read()", "client.read() + 1")}]}})
            after, discovered = scan(edited)
            self.assertEqual(after, expected)
            self.assertNotIn(client, discovered)

            # Even identical decoded source can now reach a different
            # provider if a symlink was retargeted without a notification.
            other.rename(root / "spare.crk")
            try:
                other.symlink_to(worker)
            except (OSError, NotImplementedError):
                pass
            else:
                expected = start(0).references(query)
                self.assertIn(client.as_uri(), {item["uri"] for item in expected})
                self.assertEqual(server.references(query), expected)
                other.unlink()
            (root / "spare.crk").rename(other)

            server = start(4)
            # An unannounced change to a dependency can make this same
            # importer refer to the queried declaration.
            client.write_text(client.read_text().replace("other", "worker"))
            expected = start(0).references(query)
            self.assertIn(client.as_uri(), {item["uri"] for item in expected})
            self.assertEqual(server.references(query), expected)

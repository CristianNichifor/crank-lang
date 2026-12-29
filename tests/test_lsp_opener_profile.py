"""Small notification and accounting checks for the CI-only opener experiment."""
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools.bench import profile_lsp_opener as opener


class OpenerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.main = self.root / "main.crk"
        self.worker = self.root / "worker.crk"
        self.main.write_text("import worker.{value}\nfn main() { print(value()) }\n")
        self.worker.write_text("pub fn value() -> i32 { return 7 }\n")
        self.documents = [opener.open_document(path.as_uri(), path.read_text())
                          for path in (self.main, self.worker)]

    def test_only_the_entry_gets_a_store_on_open(self):
        server = opener.OpenStoreServer(self.root)
        for document in self.documents:
            server.handle({"method": "textDocument/didOpen", "params": document})
        self.assertTrue(server.attempted)
        self.assertEqual(list(server.stores.held), [str(self.main)])
        self.assertEqual(opener.retained(server)["open"]["modules"], 2)
        self.assertFalse(any(items for group in server.published.values() for items in group.values()))

    def test_refused_store_falls_back_once_and_releases_the_slot(self):
        from crank_lang.incremental.module_unit import WholeProgram
        from crank_lang.tooling.lsp_store import BufferStore
        server = opener.OpenStoreServer(self.root)
        baseline = opener.NavigationServer(self.root)
        with patch.object(BufferStore, "check_resident", side_effect=WholeProgram("test")) as refused:
            for document in self.documents:
                for target in (server, baseline):
                    target.handle({"method": "textDocument/didOpen", "params": document})
        refused.assert_called_once()
        self.assertFalse(server.stores.held)
        self.assertEqual(server.output.getvalue(), baseline.output.getvalue())

    def test_retention_rejects_an_extra_store(self):
        server = opener.OpenStoreServer(self.root)
        server.reference_stores.held = {"a": None, "b": None}
        with self.assertRaisesRegex(AssertionError, "references stores"):
            opener.retained(server)

    def fake(self):
        empty = SimpleNamespace(held={}, limit=1)
        server = Mock(stores=empty, reference_stores=empty, output=io.BytesIO(), attempted=True)
        durations = iter([1, 2, 4])

        def notify(method, message):
            uri = message["textDocument"]["uri"]
            packet = json.dumps({"method": "textDocument/publishDiagnostics",
                                 "params": {"uri": uri, "diagnostics": []}}).encode()
            server.output.write(f"Content-Length: {len(packet)}\r\n\r\n".encode() + packet)
            return {"total_ms": next(durations), "diagnostic_rechecks": {"main.crk": 1}}

        server.notify.side_effect = notify
        server.measure.side_effect = [(["definition"], {"total_ms": 8}), (["use"], {"total_ms": 16})]
        return server

    def test_combined_cost_includes_every_stage_once_and_parity_is_required(self):
        expected = dict(zip(opener.NAVIGATION, (["definition"], ["use"])))
        args = ("open_store", self.root, {}, *self.documents, "changed", {}, expected)
        with (patch.object(opener, "OpenStoreServer", side_effect=lambda _: self.fake()),
              patch.object(opener, "peak_rss_kib", return_value=123)):
            result = opener.replay(*args)
            self.assertEqual(result["entry_path"], "store")
            self.assertEqual(result["open_ms"], 3)
            self.assertEqual(result["edit_ms"], 4)
            self.assertEqual(result["navigation_ms"], 24)
            self.assertEqual(result["total_ms"], 31)
            expected[opener.NAVIGATION[-1]] = []
            with self.assertRaisesRegex(AssertionError, "differs from fresh"):
                opener.replay(*args)

    def test_both_arms_receive_the_same_inputs_and_edited_oracle(self):
        self.main.write_text('import "project:worker"\nfn main() { print(worker.value()) }\n')
        target = {"uri": self.worker.as_uri()}
        answers = dict(zip(opener.NAVIGATION, ([target], [target, {"uri": self.main.as_uri()}])))
        keys = ("open_ms", "edit_ms", "navigation_ms", "total_ms")
        rows = [dict(zip(keys, times)) for times in ((2, 8, 3, 13), (4, 2, 4, 10))]
        with (patch.object(opener, "semantic_source", return_value="changed"),
              patch.object(opener, "fresh_answers", return_value=({}, answers)) as fresh,
              patch.object(opener, "isolated", side_effect=rows) as isolated):
            result = opener.compare(self.root, self.worker.name, "worker.value(")
        self.assertEqual(fresh.call_args.args[1][-1]["textDocument"]["text"], "changed")
        first, second = (call.args for call in isolated.call_args_list)
        self.assertEqual((first[0], second[0]), ("baseline", "open_store"))
        self.assertEqual(first[1:], second[1:])
        self.assertEqual(first[-1], answers)
        self.assertEqual(result["delta_ms"], dict(zip(keys, (2, -6, 1, -3))))

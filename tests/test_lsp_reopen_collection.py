"""One resident import may share the collection following a cached lookup."""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling import lsp_server as lsp


class ReopenCollection(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        (root / "crank.toml").write_text("")
        self.main, self.worker = root / "main.crk", root / "worker.crk"
        self.main.write_text('import "core:bytes"\nimport "project:worker"\nfn main() { print(worker.value()) }\n')
        self.worker.write_text('import "core:bytes"\npub fn value() -> i32 { return 7 }\n')
        self.server = lsp.Server(BytesIO())
        self.inbox = lsp.Inbox()
        for file in (self.main, self.worker):
            self.server.handle(self.open(file))
        self.server.handle({"method": "textDocument/didClose", "params": {
            "textDocument": {"uri": self.worker.as_uri()}}})
        self.server.handle(self.lookup("references"))
        self.server.uncollected = lsp._COLLECT_AFTER
        collector = patch.object(lsp.gc, "collect")
        self.addCleanup(collector.stop)
        self.collect = collector.start()
        self.answer(self.lookup("definition"))
        self.assertTrue(self.server.collection_due)

    def open(self, file):
        return {"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": file.as_uri(), "text": file.read_text()}}}

    def lookup(self, method):
        return {"method": "textDocument/" + method, "id": method, "params": {
            "textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": 26},
            "context": {"includeDeclaration": True}}}

    def answer(self, message):
        self.inbox.put(message)
        lsp._idle(self.server, self.inbox)
        return self.server.handle(self.inbox.take())

    def test_reopen_after_lookup_and_navigation_share_one_collection(self):
        fresh = lsp.Server(BytesIO(), stores=0)
        fresh.handle(self.open(self.main))
        message = self.open(self.worker)
        fresh.handle(message)

        def arrival(seconds):
            self.inbox.put(message)
            return False

        with patch.object(self.inbox, "quiet", arrival):
            lsp._idle(self.server, self.inbox)
        self.server.handle(self.inbox.take())
        self.assertEqual(self.server.published, fresh.published)
        for method in ("references", "definition"):
            request = self.lookup(method)
            expected = fresh.handle(request)
            self.assertTrue(expected)
            self.assertEqual(self.answer(request), expected)
        self.collect.assert_not_called()
        self.answer(self.lookup("definition"))
        self.collect.assert_called_once_with()
        self.assertEqual(self.server.uncollected, 0)

    def test_definition_first_and_no_renewal(self):
        self.answer(self.open(self.worker))
        for method in ("definition", "references"):
            self.assertTrue(self.answer(self.lookup(method)))
        self.collect.assert_not_called()
        self.answer(self.lookup("definition"))
        self.collect.assert_called_once_with()

    def test_workspace_work_still_collects_at_the_hard_limit(self):
        self.answer(self.open(self.worker))
        with patch.object(lsp.gc, "isenabled", return_value=False):
            for _ in range(lsp._COLLECT_LATEST - self.server.uncollected):
                self.server.count_garbage()
            self.collect.assert_not_called()
            self.server.count_garbage()
        self.collect.assert_called_once_with()
        self.assertFalse(self.server.reopen_due)
        self.assertEqual(self.server.uncollected, 1)

    def test_changed_text_collects_and_reports_shifted_definition(self):
        message = self.open(self.worker)
        message["params"]["textDocument"]["text"] = "// shifted\n" + self.worker.read_text()
        self.answer(message)
        self.collect.assert_called_once_with()
        self.assertEqual(self.answer(self.lookup("definition"))[0]["range"]["start"]["line"], 2)

    def test_close_to_hard_limit_collects_before_reopen(self):
        self.server.uncollected = lsp._COLLECT_LATEST - lsp._COLLECT_AFTER
        self.answer(self.open(self.worker))
        self.collect.assert_called_once_with()
        self.assertFalse(self.server.reopen_due)

    def test_quiet_after_reopen_pays_debt_before_background_analysis(self):
        self.answer(self.open(self.worker))
        self.collect.assert_not_called()
        with patch.object(self.inbox, "quiet", return_value=True), \
                patch.object(self.server, "finish_analyses",
                             side_effect=lambda _: self.collect.assert_called_once_with()):
            lsp._idle(self.server, self.inbox)
        self.assertFalse(self.server.reopen_due)

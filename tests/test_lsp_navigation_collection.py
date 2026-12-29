"""Scheduling at the edit-to-navigation boundary, without a clock or project."""
from io import BytesIO
import unittest
from unittest.mock import patch

from crank_lang.tooling import lsp_server as lsp


DEFINITION = "textDocument/definition"
REFERENCES = "textDocument/references"
CHANGE = "textDocument/didChange"


class NavigationCollection(unittest.TestCase):
    def setUp(self):
        self.server = lsp.Server(BytesIO())
        self.inbox = lsp.Inbox()
        self.inbox.current = {"method": CHANGE}
        self.server.uncollected = lsp._COLLECT_AFTER
        collector = patch.object(lsp.gc, "collect")
        self.addCleanup(collector.stop)
        self.collect = collector.start()

    def answer(self):
        lsp._idle(self.server, self.inbox)
        return self.inbox.take()

    def test_either_order_can_check_before_another_request_forces_collection(self):
        for first, second in ((REFERENCES, DEFINITION), (DEFINITION, REFERENCES)):
            with self.subTest(first=first):
                self.collect.reset_mock()
                self.server.uncollected = lsp._COLLECT_AFTER
                self.inbox.current = {"method": CHANGE}
                for number, method in enumerate((first, second, first)):
                    self.inbox.put({"method": method, "id": number})
                for number in range(2):
                    self.assertEqual(self.answer()["id"], number)
                    self.server.count_garbage()
                    self.collect.assert_not_called()
                self.assertEqual(self.answer()["id"], 2)
                self.collect.assert_called_once_with()
                self.assertEqual(self.server.uncollected, 0)
                self.assertIsNone(self.server.navigation_peer)

    def test_request_after_diagnostics_wakes_the_existing_quiet_wait(self):
        def arrival(seconds):
            self.assertEqual(seconds, lsp._REST)
            self.inbox.put({"method": REFERENCES, "id": 1})
            return False

        with patch.object(self.inbox, "quiet", side_effect=arrival), \
                patch.object(self.server, "finish_analyses") as finish:
            self.assertEqual(self.answer()["id"], 1)
        finish.assert_not_called()
        self.server.count_garbage()
        self.collect.assert_not_called()
        self.inbox.put({"method": CHANGE})
        self.assertEqual(self.answer()["method"], CHANGE)
        self.collect.assert_called_once_with()

    def test_duplicate_lookup_cannot_renew_the_pair(self):
        for number in range(2):
            self.inbox.put({"method": DEFINITION, "id": number})
        self.answer()
        self.collect.assert_not_called()
        self.answer()
        self.collect.assert_called_once_with()

    def test_cancelled_peer_and_pending_edit_do_not_defer(self):
        self.inbox.put({"method": DEFINITION, "id": 1})
        self.inbox.put({"method": REFERENCES, "id": 2})
        self.assertEqual(self.answer()["id"], 1)
        self.inbox.put({"method": "$/cancelRequest", "params": {"id": 2}})
        self.assertTrue(self.answer()["cancelled"])
        self.collect.assert_called_once_with()
        self.inbox.current = {"method": CHANGE}
        self.server.uncollected = lsp._COLLECT_AFTER
        self.server.unchecked["pending"] = None
        self.inbox.put({"method": REFERENCES, "id": 3})
        self.assertEqual(self.answer()["id"], 3)
        self.assertEqual(self.collect.call_count, 2)

    def test_no_followup_collects_before_background_work(self):
        self.inbox.put({"method": REFERENCES, "id": 1})
        self.answer()
        self.collect.assert_not_called()
        with patch.object(self.inbox, "quiet", return_value=True), \
                patch.object(self.server, "finish_analyses",
                             side_effect=lambda _: self.collect.assert_called_once_with()) as finish:
            lsp._idle(self.server, self.inbox)
        finish.assert_called_once()
        self.assertIsNone(self.server.navigation_peer)

    def test_workspace_scan_still_collects_at_the_hard_limit(self):
        self.server.uncollected = lsp._COLLECT_LATEST - 1
        self.inbox.put({"method": REFERENCES, "id": 1})
        self.answer()
        with patch.object(lsp.gc, "isenabled", return_value=False):
            self.server.count_garbage()
            self.collect.assert_not_called()
            self.server.count_garbage()
        self.collect.assert_called_once_with()
        self.assertEqual(self.server.uncollected, 1)
        self.assertIsNone(self.server.navigation_peer)

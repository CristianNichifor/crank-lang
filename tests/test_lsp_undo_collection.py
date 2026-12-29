"""One immediate same-document edit can share the next idle collection."""
from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.tooling import lsp_server as lsp


CHANGE = "textDocument/didChange"
DEFINITION = "textDocument/definition"
REFERENCES = "textDocument/references"


class UndoCollection(unittest.TestCase):
    def setUp(self):
        self.server = lsp.Server(BytesIO())
        self.inbox = lsp.Inbox()
        self.path = Path(__file__).resolve().with_suffix(".crk")
        self.server.last_edited = str(self.path)
        self.server.uncollected = lsp._COLLECT_AFTER
        self.inbox.current = self.edit()
        collector = patch.object(lsp.gc, "collect")
        self.addCleanup(collector.stop)
        self.collect = collector.start()

    def edit(self, path=None):
        return {"method": CHANGE, "params": {"textDocument": {"uri": (path or self.path).as_uri()},
                                             "contentChanges": [{"text": ""}]}}

    def next_message(self, message):
        self.inbox.put(message)
        lsp._idle(self.server, self.inbox)
        self.assertIs(self.inbox.take(), message)

    def navigate(self, first=REFERENCES, second=DEFINITION):
        for method in (first, second):
            self.next_message({"method": method, "id": method})

    def test_edit_undo_and_both_lookup_pairs_share_one_idle_collection(self):
        self.navigate()
        self.next_message(self.edit())
        self.server.count_garbage()
        self.server.count_garbage()
        self.navigate(DEFINITION, REFERENCES)
        self.collect.assert_not_called()
        self.assertEqual(self.server.uncollected, lsp._COLLECT_AFTER + 2)
        with patch.object(self.inbox, "quiet", return_value=True), \
                patch.object(self.server, "finish_analyses",
                             side_effect=lambda _: self.collect.assert_called_once_with()):
            lsp._idle(self.server, self.inbox)
        self.collect.assert_called_once_with()
        self.assertFalse(self.server.deferred_young)

    def test_second_followup_cannot_renew_even_with_no_extra_analyses(self):
        self.navigate()
        self.next_message(self.edit())
        self.navigate()
        self.next_message(self.edit())
        self.collect.assert_called_once_with(0)
        self.assertEqual(self.server.uncollected, lsp._COLLECT_AFTER)
        self.assertFalse(self.server.deferred_young)

    def test_other_file_and_high_debt_still_collect(self):
        self.navigate()
        self.next_message(self.edit(self.path.with_name("other.crk")))
        self.collect.assert_called_once_with(0)
        self.server.collect()
        self.collect.reset_mock()
        self.server.uncollected = 2 * lsp._COLLECT_AFTER
        self.navigate()
        self.next_message(self.edit())
        self.collect.assert_called_once_with(0)

    def test_workspace_scan_during_undo_cannot_cross_the_limit(self):
        self.navigate()
        self.next_message(self.edit())
        with patch.object(lsp.gc, "isenabled", return_value=False):
            for _ in range(lsp._COLLECT_LATEST - lsp._COLLECT_AFTER):
                self.server.count_garbage()
            self.collect.assert_not_called()
            self.server.count_garbage()
        self.collect.assert_called_once_with()
        self.assertEqual(self.server.uncollected, 1)
        self.assertFalse(self.server.deferred_young)

    def test_close_after_undo_collects_without_an_idle_interval(self):
        self.navigate()
        self.next_message(self.edit())
        self.next_message({"method": "textDocument/didClose"})
        self.collect.assert_called_once_with()
        self.assertFalse(self.server.deferred_young)

    def test_stream_failure_after_undo_reclaims_deferred_cycles(self):
        self.navigate()
        self.next_message(self.edit())
        with patch.object(lsp, "_run", side_effect=OSError):
            with self.assertRaises(OSError):
                lsp.run(self.server, self.inbox)
        self.collect.assert_called_once_with()

    def test_idle_undo_without_a_lookup_collects_before_background_work(self):
        self.navigate()
        self.next_message(self.edit())
        with patch.object(self.inbox, "quiet", return_value=True), \
                patch.object(self.server, "finish_analyses",
                             side_effect=lambda _: self.collect.assert_called_once_with()):
            lsp._idle(self.server, self.inbox)
        self.collect.assert_called_once_with()

    def test_cancellation_prevents_same_file_deferral(self):
        self.navigate()
        self.inbox.put({"method": "$/cancelRequest", "params": {"id": DEFINITION}})
        self.next_message(self.edit())
        self.collect.assert_called_once_with()
        self.assertFalse(self.server.deferred_young)

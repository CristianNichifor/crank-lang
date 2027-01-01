"""Exercise the opt-in syntax notification through the real request loop, without a clock or a client."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Inbox, Server, read_message, run


SYNTAX = "crank/syntaxDiagnostics"
FULL = "textDocument/publishDiagnostics"
GOOD = "fn value() -> i32 { return 7 }\nfn main() { print(value()) }\n"
UNKNOWN = "fn main() { print(missing) }\n"


class FirstResponseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"
        self.entry.write_text(GOOD, encoding="utf-8")
        self.uri = self.entry.as_uri()

    def change(self, text, version):
        return {"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": self.uri, "version": version}, "contentChanges": [{"text": text}]}}

    def definition(self, number, line):
        return {"method": "textDocument/definition", "id": number, "params": {
            "textDocument": {"uri": self.uri}, "position": {"line": line, "character": 20}}}

    def session(self, source, *arrivals, experimental=None):
        """Queue arrivals when the client receives syntax, before the next unit of server work."""
        output, inbox = io.BytesIO(), Inbox()
        server = Server(output)
        caps = {} if experimental is None else {"experimental": experimental}
        inbox.put({"method": "initialize", "id": 0, "params": {"capabilities": caps}})
        inbox.put({"method": "textDocument/didOpen", "params": {"textDocument": {
            "uri": self.uri, "version": 17, "text": source, "languageId": "crank"}}})
        events = []
        send, update = server.send, server._update_diagnostics

        def deliver(message):
            send(message)
            events.append(message.get("method", message.get("id")))
            if message.get("method") == SYNTAX and events.count(SYNTAX) == 1:
                for arrival in arrivals:
                    inbox.put(arrival)

        def check(path, *args, **kwargs):
            events.append(("check", server.documents[path]))
            return update(path, *args, **kwargs)

        def finish(enough):
            events.append("idle")
            inbox.put(None)

        with patch.object(server, "send", deliver), patch.object(server, "_update_diagnostics", check), \
                patch.object(inbox, "quiet", return_value=True), patch.object(server, "finish_analyses", finish):
            run(server, inbox)
        output.seek(0)
        initialized, *messages = iter(lambda: read_message(output), None)
        advertised = initialized["result"]["capabilities"].get("experimental", {})
        expected = isinstance(experimental, dict) and experimental.get("crankSyntaxDiagnostics") is True
        self.assertIs(advertised.get("crankSyntaxDiagnostics", False), expected)
        return messages, events

    def enabled(self, source, *arrivals):
        return self.session(source, *arrivals, experimental={"crankSyntaxDiagnostics": True})

    def test_only_explicit_boolean_opt_in_gets_extra_messages(self):
        for experimental in (None, "other-extension", {"crankSyntaxDiagnostics": False},
                             {"crankSyntaxDiagnostics": 1}):
            with self.subTest(experimental=experimental):
                messages, _ = self.session(GOOD, experimental=experimental)
                self.assertEqual([m["method"] for m in messages], [FULL])
                self.assertEqual(messages[0]["params"]["diagnostics"], [])

    def test_clean_syntax_precedes_project_check_and_does_not_hide_semantic_fault(self):
        (early, final), events = self.enabled(UNKNOWN)
        self.assertEqual(early, {"jsonrpc": "2.0", "method": SYNTAX, "params": {
            "uri": self.uri, "version": 17, "diagnostics": []}})
        self.assertLess(events.index(SYNTAX), events.index(("check", UNKNOWN)))
        self.assertEqual(final["method"], FULL)
        self.assertEqual([d["code"] for d in final["params"]["diagnostics"]], ["E101"])
        self.assertEqual([final], self.session(UNKNOWN)[0])

    def test_invalid_overlay_reports_the_editor_range_and_still_finishes(self):
        for source in ("fn main( {\n", 'fn main() { print("🌐") @ }\n'):
            with self.subTest(source=source):
                (early, final), _ = self.enabled(source)
                self.assertEqual([early["method"], final["method"]], [SYNTAX, FULL])
                self.assertEqual([final], self.session(source)[0])
                self.assertTrue(final["params"]["diagnostics"])
                self.assertEqual(early["params"]["diagnostics"], final["params"]["diagnostics"])

    def test_immediate_edit_discards_stale_semantic_work_and_moves_definition(self):
        moved = "// updated\n" + GOOD
        (early, final, reply), events = self.enabled(UNKNOWN, self.change(moved, 18), self.definition(1, 2))
        self.assertEqual([early["method"], final["method"]], [SYNTAX, FULL])
        self.assertNotIn(("check", UNKNOWN), events)
        self.assertIn(("check", moved), events)
        self.assertEqual(final["params"]["diagnostics"], [])
        self.assertEqual(reply["result"][0]["range"]["start"], {"line": 1, "character": 3})
        self.assertLess(events.index(1), events.index("idle"))

    def test_malformed_change_cannot_suppress_pending_semantic_diagnostics(self):
        expected, _ = self.session(UNKNOWN)
        for changes in ({}, {"contentChanges": [{}]}, {"contentChanges": [{"text": None}]}):
            with self.subTest(changes=changes):
                document = {"uri": self.uri, "version": 18}
                malformed = {"method": "textDocument/didChange", "params": {"textDocument": document, **changes}}
                (early, final), events = self.enabled(UNKNOWN, malformed)
                self.assertEqual(early["method"], SYNTAX)
                self.assertIn(("check", UNKNOWN), events)
                self.assertEqual([final], expected)

    def test_cancelled_navigation_does_not_cancel_next_reply_or_apply_future_edit(self):
        cancel = {"method": "$/cancelRequest", "params": {"id": 1}}
        (early, final, cancelled, answer, changed), events = self.enabled(
            GOOD, self.definition(1, 1), cancel, self.definition(2, 1), self.change(UNKNOWN, 18))
        self.assertEqual([early["method"], final["method"], changed["method"]], [SYNTAX, FULL, FULL])
        self.assertEqual(final["params"]["diagnostics"], [])
        self.assertEqual((cancelled["id"], cancelled["error"]["code"]), (1, -32800))
        self.assertEqual(answer["id"], 2)
        self.assertEqual(answer["result"][0]["range"]["start"], {"line": 0, "character": 3})
        self.assertLess(events.index(2), events.index("idle"))
        self.assertEqual([changed], self.session(UNKNOWN)[0])

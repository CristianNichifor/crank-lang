"""Exercise the opt-in syntax notification through the real request loop, without a clock or a client."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Parser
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

    def session(self, source, *arrivals, experimental=None, prior=()):
        """Queue arrivals when the client receives syntax, before the next unit of server work."""
        output, inbox = io.BytesIO(), Inbox()
        server = Server(output)
        caps = {} if experimental is None else {"experimental": experimental}
        inbox.put({"method": "initialize", "id": 0, "params": {"capabilities": caps}})
        for message in prior:
            inbox.put(message)
        inbox.put({"method": "textDocument/didOpen", "params": {"textDocument": {
            "uri": self.uri, "version": 17, "text": source, "languageId": "crank"}}})
        events = []
        send, update = server.send, server._update_diagnostics
        pending = iter(arrivals)

        def deliver(message):
            send(message)
            events.append(message.get("method", message.get("id")))
            if message.get("method") == SYNTAX and message["params"]["uri"] == self.uri:
                for arrival in pending:
                    inbox.put(arrival)

        def check(path, *args, **kwargs):
            events.append(("check", server.documents[path]))
            if kwargs.get("saved"):
                events.append("saved")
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

    def enabled(self, source, *arrivals, prior=()):
        return self.session(source, *arrivals, experimental={"crankSyntaxDiagnostics": True}, prior=prior)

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

    def test_save_after_preview_checks_only_once_and_preserves_semantic_fault(self):
        save = {"method": "textDocument/didSave", "params": {"textDocument": {"uri": self.uri}}}
        (early, final), events = self.enabled(UNKNOWN, save)
        self.assertEqual(early["method"], SYNTAX)
        self.assertEqual(events.count(("check", UNKNOWN)), 1)
        self.assertIn("saved", events)
        self.assertEqual([final], self.session(UNKNOWN)[0])

    def test_close_after_preview_does_not_publish_stale_diagnostics(self):
        close = {"method": "textDocument/didClose", "params": {"textDocument": {"uri": self.uri}}}
        (early,), events = self.enabled(UNKNOWN, close)
        self.assertEqual(early["method"], SYNTAX)
        self.assertNotIn(("check", UNKNOWN), events)

    def test_unsaved_module_immediately_edited_still_repairs_missing_import(self):
        importer = self.uri
        source = "import worker.{value}\nfn main() { print(value()) }\n"
        opened = {"method": "textDocument/didOpen", "params": {"textDocument": {
            "uri": importer, "version": 1, "text": source, "languageId": "crank"}}}
        lookup = self.definition(1, 1)
        self.uri = self.entry.with_name("worker.crk").as_uri()
        module = "pub fn value() -> i32 { return 7 }\n"
        messages, _ = self.enabled(module, self.change("// edited\n" + module, 18), lookup, prior=[opened])
        diagnostics = [m["params"]["diagnostics"] for m in messages
                       if m.get("method") == FULL and m["params"]["uri"] == importer]
        self.assertTrue(diagnostics[0])
        self.assertEqual(diagnostics[-1], [])
        target = messages[-1]["result"][0]
        self.assertEqual((target["uri"], target["range"]["start"]["line"]), (self.uri, 1))

    def test_preview_parse_is_reused_by_full_check(self):
        with patch.object(Parser, "program", autospec=True, side_effect=Parser.program) as parse:
            (early, final), _ = self.enabled(GOOD)
        self.assertEqual([early["method"], final["method"]], [SYNTAX, FULL])
        self.assertEqual(final["params"]["diagnostics"], [])
        self.assertEqual(parse.call_count, 1)

    def test_following_manifest_edit_cannot_strand_source_diagnostics_at_idle(self):
        manifest = self.entry.with_name("crank.toml")
        manifest.write_text("", encoding="utf-8")
        edit = {"method": "textDocument/didChange", "params": {
            "textDocument": {"uri": manifest.as_uri(), "version": 1},
            "contentChanges": [{"text": "[permissions]\n"}]}}
        (early, final), events = self.enabled(GOOD, self.change(UNKNOWN, 18), edit)
        self.assertEqual(early["method"], SYNTAX)
        self.assertNotIn(("check", GOOD), events)
        self.assertEqual([final], self.session(UNKNOWN)[0])

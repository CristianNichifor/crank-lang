"""Check the policy control and accounting for the initial editor store."""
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

    def test_each_profile_entry_reaches_the_production_opening_policy(self):
        # Stop at the store decision, before checking any application.
        class Decision(Exception):
            pass

        for project in opener.PROJECTS:
            root = opener.ROOT / "applications" / project
            main = root / "main.crk"
            document = opener.open_document(opener.uri_from_path(main), main.read_text())
            for arm in ("baseline", "open_store"):
                with self.subTest(project=project, arm=arm):
                    server = opener.opening_server(arm, root)
                    server.handle({"method": "initialize", "params": {"rootUri": root.as_uri()}})
                    with patch.object(server.stores, "check", side_effect=Decision) as check, self.assertRaises(Decision):
                        server.handle({"method": "textDocument/didOpen", "params": document})
                    self.assertEqual(check.call_args.args[2], arm == "open_store")

    def test_control_only_disables_the_initial_store(self):
        control, candidate = SimpleNamespace(initial_store=True), SimpleNamespace(initial_store=True)
        with patch.object(opener, "NavigationServer", side_effect=[control, candidate]):
            self.assertIs(opener.opening_server("baseline", self.root), control)
            self.assertIs(opener.opening_server("open_store", self.root), candidate)
        self.assertIs(control.initial_store, False)
        self.assertIs(candidate.initial_store, True)
        # Enabling the candidate in the harness would conceal a policy change.
        with (patch.object(opener, "NavigationServer", return_value=SimpleNamespace(initial_store=False)),
              self.assertRaisesRegex(AssertionError, "production default")):
            opener.opening_server("open_store", self.root)

    def test_a_refused_attempt_differs_from_an_inactive_control(self):
        notice = {"diagnostic_starts": [], "diagnostic_rechecks": {}, "retained": {"open": {"stores": 0}}}
        self.assertEqual(opener.opening_path("baseline", notice), "ordinary")
        with self.assertRaisesRegex(AssertionError, "never attempted"):
            opener.opening_path("open_store", notice)
        notice["diagnostic_starts"].append("main.crk")
        self.assertEqual(opener.opening_path("open_store", notice), "fallback")
        notice["diagnostic_rechecks"]["main.crk"] = 1
        self.assertEqual(opener.opening_path("open_store", notice), "fallback")
        with self.assertRaisesRegex(AssertionError, "disabled"):
            opener.opening_path("baseline", notice)

    def test_notification_records_starts_even_when_no_store_answers(self):
        server = opener.NavigationServer(self.root)
        def handle(*args):
            server.stores.check(str(self.main), {}, make=True)
            server.stores.check(str(self.worker), {}, make=False)
            return None, 0, {}
        with (patch.object(server, "_timed_handle", side_effect=handle),
              patch.object(server.stores, "check", return_value=None)):
            notice = server.notify("textDocument/didOpen", self.documents[0])
        self.assertEqual(notice["diagnostic_starts"], ["main.crk"])
        self.assertEqual(notice["diagnostic_rechecks"], {})

    def test_retention_rejects_an_extra_store(self):
        server = opener.NavigationServer(self.root)
        server.reference_stores.held = {"a": None, "b": None}
        with self.assertRaisesRegex(AssertionError, "references stores"):
            opener.retained(server)

    def fake(self):
        empty = SimpleNamespace(held={}, limit=1)
        stores = SimpleNamespace(held={str(self.main): (SimpleNamespace(modules={}), 1)}, limit=1)
        server = Mock(stores=stores, reference_stores=empty, output=io.BytesIO(), initial_store=True)
        durations = iter([1, 2, 4])

        def notify(method, message):
            uri = message["textDocument"]["uri"]
            packet = json.dumps({"method": "textDocument/publishDiagnostics",
                                 "params": {"uri": uri, "diagnostics": []}}).encode()
            server.output.write(f"Content-Length: {len(packet)}\r\n\r\n".encode() + packet)
            return {"total_ms": next(durations), "diagnostic_starts": ["main.crk"],
                    "diagnostic_rechecks": {"main.crk": 1}}

        server.notify.side_effect = notify
        server.measure.side_effect = [(["definition"], {"total_ms": 8}), (["use"], {"total_ms": 16})]
        return server

    def test_combined_cost_includes_every_stage_once_and_parity_is_required(self):
        expected = dict(zip(opener.NAVIGATION, (["definition"], ["use"])))
        args = ("open_store", self.root, {}, *self.documents, "changed", {}, expected)
        with (patch.object(opener, "NavigationServer", side_effect=lambda _: self.fake()),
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

"""Edits that wait together are checked once, and every request is answered from the text it was sent for."""
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Inbox, Server, read_message, run, uri_from_path

LEAF = "pub fn value() -> i32 { return 7 }\n"
MAIN = "import leaf.{value}\nfn main() { print(value()) }\n"


class Session(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.leaf, self.main = root / "leaf.crk", root / "main.crk"
        self.leaf.write_text(LEAF)
        self.main.write_text(MAIN)

    def text(self, file, event, text=None, **more):
        params = {"textDocument": {"uri": uri_from_path(file)}, **more}
        if event == "didOpen": params["textDocument"]["text"] = text
        if event == "didChange": params["contentChanges"] = [{"text": text}]
        return {"method": "textDocument/" + event, "params": params}

    def play(self, *messages, together=True):
        """(what the server sent, the entries it checked): with all messages waiting, or each handled alone."""
        output, inbox = io.BytesIO(), Inbox()
        server = Server(output)
        checked, check = [], server._update_diagnostics
        def counted(path, *targets, **options):
            checked.append(Path(path).name)
            return check(path, *targets, **options)
        messages = [json.loads(json.dumps(message)) for message in messages]
        with patch.object(server, "_update_diagnostics", counted):
            if together:
                for message in (*messages, None): inbox.put(message)
                run(server, inbox)
            else:
                for message in messages:
                    inbox.put(message)
                    inbox.put(None)
                    run(server, inbox)
        output.seek(0)
        return list(iter(lambda: read_message(output), None)), checked

    def last(self, sent):
        """The diagnostics that the client shows in the end."""
        return {message["params"]["uri"]: message["params"]["diagnostics"] for message in sent if "method" in message}

    def answers(self, sent): return [{key: held for key, held in message.items() if key != "jsonrpc"} for message in sent if "id" in message]

    def test_only_the_newest_text_is_checked(self):
        edits = [self.text(self.main, "didOpen", MAIN), *(self.text(self.main, "didChange", text) for text in (
            MAIN + "fn a() { missing() }\n", MAIN + "fn a( {\n", MAIN + "fn a() { absent() }\n"))]
        merged, checked = self.play(*edits)
        alone, each = self.play(*edits, together=False)
        self.assertEqual((checked, each), (["main.crk"] * 2, ["main.crk"] * 4))
        self.assertEqual(self.last(merged), self.last(alone))
        self.assertIn("absent", self.last(merged)[uri_from_path(self.main)][0]["message"])

    def test_edits_of_two_files_check_each_entry_once(self):
        messages = [self.text(self.main, "didOpen", MAIN), self.text(self.leaf, "didOpen", LEAF),
                    self.text(self.leaf, "didChange", LEAF.replace("i32", "bool").replace("7", "true")),
                    self.text(self.main, "didChange", MAIN + "fn b() -> i32 { return value() }\n")]
        for order in (messages, [*messages[:2], messages[3], messages[2]]):
            merged, checked = self.play(*order)
            alone, _ = self.play(*order, together=False)
            self.assertEqual(sorted(checked), ["leaf.crk", "leaf.crk", "main.crk", "main.crk", "main.crk"])
            self.assertEqual(self.last(merged), self.last(alone))
            self.assertTrue(self.last(merged)[uri_from_path(self.main)])

    def test_a_request_between_edits_sees_the_text_before_it(self):
        def named(name): return MAIN.replace("fn main", f"fn {name}() {{ }}\nfn main")
        def ask(number, method): return {"id": number, **self.text(self.main, method)}
        messages = [self.text(self.main, "didOpen", MAIN), self.text(self.main, "didChange", named("first")),
                    self.text(self.main, "didChange", named("second")), ask(1, "documentSymbol"),
                    self.text(self.main, "didChange", named("third")), ask(2, "foldingRange"), ask(3, "formatting"),
                    self.text(self.main, "didChange", named("fourth")), ask(4, "documentSymbol")]
        merged, checked = self.play(*messages)
        alone, _ = self.play(*messages, together=False)
        self.assertEqual(self.answers(merged), self.answers(alone))
        self.assertEqual([message["id"] for message in self.answers(merged)], [1, 2, 3, 4])
        names = {message["id"]: [symbol["name"] for symbol in message["result"]] for message in self.answers(merged) if message["id"] in {1, 4}}
        self.assertEqual(names, {1: ["second", "main"], 4: ["fourth", "main"]})
        self.assertEqual(len(checked), 3)  # opened, before request 1, before request 4

    def test_a_save_checks_the_edits_before_it(self):
        moved = "type Own { x: i32 }\nimpl cleanup.Cleanup for Own { fn cleanup(self: mut Own) { } }\n"
        text = 'import "base:cleanup"\n' + moved + "fn take(o: move Own) { }\nfn main() { let o = Own { x: 1 } take(move o) take(move o) }\n"
        edits = [self.text(self.main, "didOpen", MAIN), self.text(self.main, "didChange", MAIN + "// x\n"), self.text(self.main, "didChange", text)]
        merged, checked = self.play(*edits, self.text(self.main, "didSave"))
        alone, _ = self.play(*edits, self.text(self.main, "didSave"), together=False)
        self.assertEqual(len(checked), 2)
        self.assertEqual(self.last(merged), self.last(alone))
        self.assertTrue(self.last(merged)[uri_from_path(self.main)])
        # A save of another file leaves an edit unsaved, and its check says less.
        others = [self.text(self.leaf, "didOpen", LEAF), *edits, self.text(self.leaf, "didSave")]
        self.assertEqual(self.last(self.play(*others)[0]), self.last(self.play(*others, together=False)[0]))

    def test_an_edit_before_a_close_and_a_config_change(self):
        for after in (self.text(self.main, "didClose"), self.text(self.main.with_name("crank.toml"), "didSave")):
            messages = [self.text(self.leaf, "didOpen", LEAF), self.text(self.main, "didOpen", MAIN),
                        self.text(self.leaf, "didChange", LEAF.replace("value", "other")), self.text(self.main, "didChange", MAIN + "// y\n"), after]
            self.assertEqual(self.last(self.play(*messages)[0]), self.last(self.play(*messages, together=False)[0]))

    def test_a_cancelled_request_is_refused_and_does_not_separate_edits(self):
        messages = [self.text(self.main, "didOpen", MAIN), self.text(self.main, "didChange", MAIN + "// 1\n"),
                    {"id": 7, **self.text(self.main, "documentSymbol")}, {"id": 8, **self.text(self.main, "foldingRange")},
                    self.text(self.main, "didChange", MAIN + "// 2\n"), {"method": "$/cancelRequest", "params": {"id": 7}},
                    {"method": "$/cancelRequest", "params": {"id": 99}}]
        sent, checked = self.play(*messages)
        first, second = self.answers(sent)
        self.assertEqual((first["id"], first["error"]["code"], second["id"]), (7, -32800, 8))
        self.assertEqual(len(checked), 2)

    def test_the_reader_stops_at_exit_and_passes_a_fault_on(self):
        def frame(message):
            body = json.dumps(message).encode()
            return b"Content-Length: %d\r\n\r\n" % len(body) + body
        stream = io.BytesIO(frame({"id": 1, "method": "shutdown"}) + frame({"method": "exit"}) + b"left")
        inbox = Inbox()
        reader = threading.Thread(target=inbox.fill, args=(stream,))
        reader.start()
        self.assertEqual(run(Server(io.BytesIO()), inbox), 0)
        reader.join()
        self.assertEqual(stream.read(), b"left")
        inbox = Inbox()
        inbox.fill(io.BytesIO(b"Something: 1\r\n\r\n"))
        with self.assertRaisesRegex(ValueError, "Content-Length"): run(Server(io.BytesIO()), inbox)


if __name__ == "__main__":
    unittest.main()

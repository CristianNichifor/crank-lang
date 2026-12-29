import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import crank
from tools.bench.benchmark_lsp import BROKEN, CLEAN, Client, copy_workload
from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import LineIndex, Server, path_from_uri, read_message, uri_from_path


class ProtocolTests(unittest.TestCase):
    def test_file_uri_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = (Path(directory) / "space # % \u00e6.crk").resolve()
            path.touch()
            uri = uri_from_path(path)
            self.assertEqual(Path(path_from_uri(uri)), path)
            self.assertEqual(uri_from_path(path_from_uri(uri)), uri)
            if sys.platform == "win32" and path.drive.endswith(":"):
                encoded_drive = uri.replace(path.drive + "/", path.drive[:-1] + "%3A/", 1)
                self.assertEqual(Path(path_from_uri(encoded_drive)), path)
            elif sys.platform != "win32":
                # Double leading slashes are valid POSIX paths, not a URI authority.
                double_slash_uri = uri.replace("file:///", "file:////", 1)
                self.assertEqual(Path(path_from_uri(double_slash_uri)), path)

    def test_stdio_preserves_binary_framing(self):
        messages = [
            {"id": 1, "method": "initialize", "params": {"capabilities": {}, "clientInfo": {"name": "Cr\u00e4nk"}}},
            {"id": 2, "method": "shutdown", "params": None},
            {"method": "exit", "params": None},
        ]
        frames = []
        for message in messages:
            body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8")
            frames.append(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        result = subprocess.run([sys.executable, str(ROOT / "crank"), "lsp"], input=b"".join(frames),
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = io.BytesIO(result.stdout)
        replies = []
        for _ in range(2):
            header = output.readline()
            self.assertRegex(header, rb"^Content-Length: [0-9]+\r\n$")
            self.assertEqual(output.readline(), b"\r\n")
            length = int(header.split(b":")[1])
            body = output.read(length)
            self.assertEqual(len(body), length)
            replies.append(json.loads(body))
        self.assertEqual(output.read(), b"")
        self.assertEqual([reply["id"] for reply in replies], [1, 2])
        self.assertTrue(replies[0]["result"]["capabilities"]["definitionProvider"])
        self.assertIsNone(replies[1]["result"])

    def test_client_times_out_waiting_for_diagnostics(self):
        client = Client()
        self.addCleanup(client.stop)
        client.request("initialize", {"capabilities": {}})
        client.timeout = 0.1
        uri = "file:///no-diagnostics-requested.crk"
        with self.assertRaisesRegex(TimeoutError, "diagnostics for " + uri):
            client.diagnostics_for(uri)
        self.assertIsNone(client.process.poll())


class CorpusTests(unittest.TestCase):
    """One server over many files, called without the loop that turns an exception into an error reply."""

    def setUp(self):
        self.output, self.shown = io.BytesIO(), {}
        self.server = Server(self.output)
        self.server.handle({"method": "initialize", "params": {"capabilities": {"general": {"positionEncodings": ["utf-32"]}}, "rootUri": None}})

    def send(self, method, path, document=(), **more):
        return self.server.handle({"method": "textDocument/" + method,
                                   "params": {"textDocument": {"uri": uri_from_path(path), **dict(document)}, **more}})

    def diagnostics(self):
        """What the editor shows now, in all files."""
        self.output.seek(0)
        for message in iter(lambda: read_message(self.output), None):
            self.shown[message["params"]["uri"]] = message["params"]["diagnostics"]
        self.output.seek(0)
        self.output.truncate()
        return sorted((item["code"], item["range"]["start"]["line"] + 1, item["range"]["start"]["character"] + 1, item["message"])
                      for items in self.shown.values() for item in items)

    @staticmethod
    def command(path):
        """The diagnostics of crank check --json, as the server words them."""
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()): crank.main(["check", "--json", str(path)])
        return sorted((issue["code"], issue["line"], issue["column"], "\n".join([
            issue["message"], *([f"help: {issue['hint']}"] if issue["hint"] else ()),
            *(f"{note['file']}:{note['line']}:{note['column']} {note['message']}" for note in issue.get("notes", ()))]))
            for issue in json.loads(output.getvalue())["issues"])

    def session(self, path):
        """Open, edit, hover on each declaration, save and close; the text of the hovers."""
        text, hovers = path.read_text(), []
        self.send("didOpen", path, {"text": text})
        self.send("didChange", path, contentChanges=[{"text": text + "\n// edit\n"}])
        for symbol in self.send("documentSymbol", path):
            for item in (symbol, *symbol.get("children", ())):
                found = self.send("hover", path, position=item["selectionRange"]["start"])
                if found is not None: hovers.append(found["contents"]["value"])
        self.send("didChange", path, contentChanges=[{"text": text}])
        self.send("didSave", path)  # ownership is checked on save
        self.assertEqual(self.diagnostics(), self.command(path))
        self.send("didClose", path)
        self.assertEqual(self.diagnostics(), [])
        return hovers

    def test_sessions_over_the_corpus(self):
        files = sorted((ROOT / "tests/reject").glob("error-include-*.crk"))
        for folder in ("tests/pass", "tests/reject", "examples"): files += sorted((ROOT / folder).glob("*.crk"))[::60]
        for path in files:
            with self.subTest(path.name): self.session(path)

    def test_hover_shows_an_include_that_the_check_refused(self):
        self.assertIn("```crank\nenum E { include E, B }\n```", self.session(ROOT / "tests/reject/error-include-self.crk"))


class ProjectRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.output = io.BytesIO()
        self.server = Server(self.output)
        self.shown = {}
        self.server.handle({"method": "initialize", "params": {"capabilities": {
            "textDocument": {"publishDiagnostics": {"relatedInformation": True}}}}})

    def send(self, method, path, document=(), **more):
        return self.server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": uri_from_path(path), **dict(document)}, **more}})

    def state(self, path):
        self.output.seek(0)
        for message in iter(lambda: read_message(self.output), None):
            params = message["params"]
            self.shown[params["uri"]] = params["diagnostics"]
        self.output.seek(0)
        self.output.truncate()
        return self.shown.get(uri_from_path(path), [])

    @staticmethod
    def position(text, needle, shift=0):
        return LineIndex(text).position(text.index(needle) + shift, "utf-16")

    def open(self, path):
        text = path.read_text()
        self.send("didOpen", path, {"text": text})
        self.assertEqual(self.state(path), [])
        return text

    def change(self, path, text):
        self.send("didChange", path, contentChanges=[{"text": text}])
        return self.state(path)

    def copy_project(self, name):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        project = Path(directory.name).resolve() / name
        shutil.copytree(ROOT / "applications" / name, project)
        return project

    def test_formatter_completion_and_rename_after_an_incomplete_binding(self):
        path = ROOT / "applications/formatter/syntax/source.crk"
        original = self.open(path)
        binding = "let scanned = lexer.scan(source)"
        use = next(line for line in original.splitlines() if "scanned.tokens" in line)
        indentation = len(use) - len(use.lstrip())
        query = self.position(original, use, indentation)
        prior = self.send("completion", path, position=query)
        self.assertIn("scanned", [item["label"] for item in prior["items"]])

        # The incomplete initializer leaves the lexer call's closing paren missing.
        broken = original.replace(binding, "let lexed = lexer.scan(source,")
        self.assertTrue(self.change(path, broken))
        query = self.position(broken, use, indentation)
        offered = self.send("completion", path, position=query)
        labels = [item["label"] for item in offered["items"]]
        self.assertIn("source", labels)
        self.assertNotIn("scanned", labels)

        repaired = original.replace("scanned", "lexed")
        self.assertEqual(self.change(path, repaired), [])
        use = self.position(repaired, "lexed.tokens")
        definition, = self.send("definition", path, position=use)
        self.assertEqual(definition["range"]["start"], self.position(repaired, "lexed ="))
        changes = self.send("rename", path, position=use, newName="scanned")["changes"]
        self.assertEqual(list(changes), [uri_from_path(path)])
        self.assertEqual(len(changes[uri_from_path(path)]), repaired.count("lexed"))
        self.assertEqual(self.server.apply_changes(repaired, [
            {"range": edit["range"], "text": edit["newText"]} for edit in reversed(changes[uri_from_path(path)])]),
            original)
        self.assertEqual(path.read_text(), original)

    def test_build_tool_signature_uses_unsaved_import_while_the_call_is_incomplete(self):
        project = self.copy_project("build_tool")
        caller = project / "main.crk"
        dependency = caller.parent / "plan/digest.crk"
        main, digest = self.open(caller), self.open(dependency)
        partial = "digest.content(result, "
        call = partial + "chunk[0..count])"
        broken = main.replace(call, partial)
        self.assertTrue(self.change(caller, broken))
        position = self.position(broken, partial, len(partial))
        old, = self.send("signatureHelp", caller, position=position)["signatures"]
        self.assertEqual(old["label"], "fn content(digest: u64, data: []u8) -> u64")
        unknown = partial.replace("digest.", "missing.")
        changed_qualifier = broken.replace(partial, unknown)
        self.assertTrue(self.change(caller, changed_qualifier))
        unknown_position = self.position(changed_qualifier, unknown, len(unknown))
        self.assertIsNone(self.send("signatureHelp", caller, position=unknown_position))
        self.change(caller, broken)

        interface = digest.replace("content(digest: u64, data: []u8)", "content(digest: u64, data: []u8, count: usize)")
        interface = re.sub(r'(content\(START, "[^"]*")\)', r'\1, 0)', interface)
        self.assertEqual(self.change(dependency, interface), [])
        self.assertEqual(dependency.read_text(), digest)
        new, = self.send("signatureHelp", caller, position=position)["signatures"]
        self.assertEqual(new["label"], "fn content(digest: u64, data: []u8, count: usize) -> u64")
        self.assertIn("E802", [item["code"] for item in self.change(caller, main)])

        dependency.write_bytes(interface.encode("utf-8"))
        self.send("didSave", dependency)
        self.assertEqual(lock_command(project, out=lambda _: None), 0)
        self.send("didSave", project / "crank.lock")
        self.assertIn("E108", [item["code"] for item in self.state(caller)])
        fixed = main.replace(call, partial + "chunk[0..count], count)")
        self.assertEqual(self.change(caller, fixed), [])
        self.send("didClose", dependency)
        self.assertEqual(self.state(caller), [])

    def test_kv_redirected_loan_locations_and_recovery(self):
        path = self.copy_project("kv") / "log/record.crk"
        original = self.open(path)
        conflict = "scratch[0] = 4"
        broken = original.replace("    let body = checksum.of(tables, made", (
            "    mut scratch = [16]u8 { repeat 0 }\n"
            "    made = scratch[0..]\n"
            f"    {conflict}\n"
            "    let body = checksum.of(tables, made"))
        self.change(path, broken)
        path.write_text(broken)
        self.send("didSave", path)
        issue, = self.state(path)
        self.assertEqual(issue["code"], "E172")
        self.assertEqual(issue["range"]["start"]["line"], self.position(broken, conflict)["line"])
        storage, borrower, last_use = issue["relatedInformation"]
        lines = LineIndex(broken)
        for note, word in ((storage, "scratch"), (borrower, "made"), (last_use, "made")):
            location = note["location"]
            self.assertEqual(location["uri"], uri_from_path(path))
            start = lines.offset(location["range"]["start"], "utf-16")
            end = lines.offset(location["range"]["end"], "utf-16")
            self.assertEqual(broken[start:end], word)
        self.assertIn("Storage scratch declared here", storage["message"])
        self.assertIn("Last explicit use of made", last_use["message"])
        self.assertEqual(self.change(path, original), [])
        path.write_text(original)
        self.send("didSave", path)
        self.assertEqual(self.state(path), [])


class LanguageServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.workload = copy_workload(self.directory.name)
        self.main = (self.workload / "main.crk").resolve()
        self.uri = uri_from_path(self.main)
        self.client = Client()

    def tearDown(self):
        try:
            self.client.stop()
        finally:
            self.directory.cleanup()

    def open(self, text, *, check_item_docs=False):
        params = {"processId": None, "capabilities": {}}
        if check_item_docs:
            params["initializationOptions"] = {"checkItemDocs": True}
        reply = self.client.request("initialize", params)
        self.assertTrue(reply["result"]["capabilities"]["definitionProvider"])
        self.client.notify("textDocument/didOpen", {"textDocument": {
            "uri": self.uri, "languageId": "crank", "version": 1, "text": text}})
        return self.client.diagnostics_for(self.uri)

    def change(self, version, text):
        self.client.notify("textDocument/didChange", {"textDocument": {"uri": self.uri, "version": version},
                                                     "contentChanges": [{"text": text}]})
        return self.client.diagnostics_for(self.uri)

    def test_unsaved_edits_publish_and_clear_checker_diagnostics(self):
        clean = self.main.read_text()
        self.assertEqual(self.open(clean), [])
        broken = self.change(2, clean.replace(CLEAN, BROKEN))
        self.assertEqual(len(broken), 1)
        line = clean.split("\n").index(CLEAN)
        self.assertEqual(broken[0]["range"]["start"]["line"], line)
        self.assertRegex(broken[0]["code"], r"^E\d+$")
        self.assertEqual(self.main.read_text(), clean)  # the overlay never writes the file
        self.assertEqual(self.change(3, clean), [])
        self.client.notify("textDocument/didSave", {"textDocument": {"uri": self.uri}})
        self.assertEqual(self.client.diagnostics_for(self.uri), [])
        self.assertEqual(self.client.close(), 0)

    def test_checked_documentation_is_opt_in(self):
        source = "/// [unresolved] {unresolved}\n\nfn main() {}\n"
        self.assertEqual(self.open(source), [])

    def test_checked_documentation_ranges_and_quick_fixes_use_utf16_overlay(self):
        source = (
            "const LIMIT: i32 = 8\r\n"
            "fn amount() -> i32 { return LIMIT }\r\n"
            "/// 🦀 [amout] {LIMT}\r\n"
            "/// {not\r\n"
            "/// constant}\r\n"
            "/// ```crk test unknown-option\r\n"
            "/// this is not Crank and cannot run\r\n"
            "/// ```\r\n"
            "fn main() {}\r\n"
            "/// detached\r\n"
        )
        self.assertNotEqual(self.main.read_text(), source)
        issues = self.open(source, check_item_docs=True)
        self.assertEqual([issue["code"] for issue in issues], ["E821", "E822", "E822", "E820"])
        self.assertEqual([issue["range"] for issue in issues], [
            {"start": {"line": 2, "character": 7}, "end": {"line": 2, "character": 14}},
            {"start": {"line": 2, "character": 15}, "end": {"line": 2, "character": 21}},
            {"start": {"line": 3, "character": 4}, "end": {"line": 4, "character": 13}},
            {"start": {"line": 9, "character": 0}, "end": {"line": 9, "character": 3}},
        ])
        self.assertEqual([issue.get("data") for issue in issues],
                         [{"replacement": "[amount]"}, {"replacement": "{LIMIT}"}, None, None])
        document = {"textDocument": {"uri": self.uri}}
        fixes = self.client.request("textDocument/codeAction", {
            **document, "range": issues[0]["range"], "context": {"diagnostics": issues}})["result"]
        self.assertEqual([fix["edit"]["changes"][self.uri][0] for fix in fixes], [
            {"range": issues[0]["range"], "newText": "[amount]"},
            {"range": issues[1]["range"], "newText": "{LIMIT}"},
        ])
        edits = [fix["edit"]["changes"][self.uri][0] for fix in reversed(fixes)]
        self.client.notify("textDocument/didChange", {"textDocument": {"uri": self.uri, "version": 2},
                           "contentChanges": [{"range": edit["range"], "text": edit["newText"]} for edit in edits]})
        self.assertEqual([issue["code"] for issue in self.client.diagnostics_for(self.uri)], ["E822", "E820"])
        fixed = source.replace("[amout]", "[amount]").replace("{LIMT}", "{LIMIT}")
        fixed = fixed.replace("/// {not\r\n/// constant}\r\n", "").replace("/// detached\r\n", "")
        self.assertEqual(self.change(3, fixed), [])

    def test_checked_documentation_refreshes_after_applying_rename(self):
        source = ("fn amount() -> i32 { return 7 }\n"
                  "/// Uses [amount].\n"
                  "fn main() -> i32 { return amount() }\n")
        self.assertEqual(self.open(source, check_item_docs=True), [])
        edit = self.client.request("textDocument/rename", {
            "textDocument": {"uri": self.uri}, "newName": "total",
            "position": {"line": 0, "character": 4}})["result"]
        changes = edit["changes"][self.uri]
        self.assertEqual(len(changes), 2)
        lines = LineIndex(source)
        ranges = [(lines.offset(change["range"]["start"], "utf-16"),
                   lines.offset(change["range"]["end"], "utf-16"), change["newText"])
                  for change in changes]
        for start, end, new in sorted(ranges, reverse=True):
            source = source[:start] + new + source[end:]
        issue, = self.change(2, source)
        self.assertEqual(issue["code"], "E821")
        self.assertEqual(issue["range"], {
            "start": {"line": 1, "character": 9}, "end": {"line": 1, "character": 17},
        })
        self.assertEqual(self.change(3, source.replace("[amount]", "[total]")), [])

    def test_checked_documentation_rechecks_imported_overlay_constants(self):
        helper = self.workload / "doc_limits.crk"
        scalar = "pub const LIMIT: i32 = 8\n"
        helper.write_text(scalar, encoding="utf-8")
        self.assertEqual(self.open("import doc_limits.{LIMIT}\n/// {LIMIT}\nfn main() {}\n",
                                   check_item_docs=True), [])
        uri = uri_from_path(helper.resolve())
        self.client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": "crank", "version": 1, "text": scalar}})
        self.assertEqual(self.client.diagnostics_for(uri), [])
        self.assertEqual(self.client.diagnostics_for(self.uri), [])
        self.client.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": 2},
                           "contentChanges": [{"text": "pub const LIMIT: [1]i32 = [1]i32 { 4 }\n"}]})
        self.assertEqual(self.client.diagnostics_for(uri), [])
        issue, = self.client.diagnostics_for(self.uri)
        self.assertEqual(issue["code"], "E822")
        self.assertEqual(helper.read_text(encoding="utf-8"), scalar)
        self.client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        self.assertEqual(self.client.diagnostics_for(uri), [])
        self.assertEqual(self.client.diagnostics_for(self.uri), [])

    def test_syntax_error_reports_one_diagnostic(self):
        clean = self.main.read_text()
        self.open(clean)
        found = self.change(2, clean.replace(CLEAN, CLEAN.replace("{ return", "{ return )")))
        self.assertEqual(len(found), 1)

    def test_definition_of_local_and_imported_functions(self):
        clean = self.main.read_text()
        self.open(clean)
        lines = clean.split("\n")
        call_line = next(i for i, text in enumerate(lines) if "lexical_stage(data) catch 1" in text)
        column = lines[call_line].index("lexical_stage(data)") + 2
        local = self.client.request("textDocument/definition", {
            "textDocument": {"uri": self.uri}, "position": {"line": call_line, "character": column}})["result"]
        self.assertEqual(local[0]["uri"], self.uri)
        declared = local[0]["range"]["start"]
        self.assertTrue(lines[declared["line"]][declared["character"]:].startswith("lexical_stage("))
        self.assertIn("fn ", lines[declared["line"]])
        line = lines.index(CLEAN)
        imported = self.client.request("textDocument/definition", {
            "textDocument": {"uri": self.uri},
            "position": {"line": line, "character": CLEAN.index("evaluate(") + 1}})["result"]
        evaluator = (self.workload / "evaluator.crk").resolve()
        self.assertEqual(imported[0]["uri"], uri_from_path(evaluator))
        start = imported[0]["range"]["start"]
        self.assertTrue(evaluator.read_text().split("\n")[start["line"]][start["character"]:].startswith("evaluate"))


    def position_of(self, lines, needle, offset=0, occurrence=0):
        found = [(i, text.index(needle)) for i, text in enumerate(lines) if needle in text][occurrence]
        return {"line": found[0], "character": found[1] + offset}

    def test_hover_shows_parameter_type_and_function_signature(self):
        clean = self.main.read_text()
        self.open(clean)
        lines = clean.split("\n")
        call = self.position_of(lines, "lexical_stage(data) catch 1", 2)
        hover = self.client.request("textDocument/hover", {
            "textDocument": {"uri": self.uri}, "position": call})["result"]
        self.assertIn("fn lexical_stage(data: []u8)", hover["contents"]["value"])
        argument = self.position_of(lines, "lexical_stage(data) catch 1", len("lexical_stage(") + 1)
        hover = self.client.request("textDocument/hover", {
            "textDocument": {"uri": self.uri}, "position": argument})["result"]
        self.assertIn("data: []u8", hover["contents"]["value"])

    def test_json_hover_and_signature_help_show_transitive_effects(self):
        helper = self.workload / "effects_helper.crk"
        helper.write_text("export fn relay(n: i32) -> i32 { emit(n) return n }\n"
                          "fn emit(n: i32) { print(n) }\n")
        source = "import effects_helper.{relay}\nfn main() -> i32 { return relay(1) }\n"
        self.assertEqual(self.open(source), [])
        line = source.splitlines()[1]
        document = {"textDocument": {"uri": self.uri}}
        call = line.index("relay(")
        hover = self.client.request("textDocument/hover", {
            **document, "position": {"line": 1, "character": call + 1}})["result"]
        self.assertEqual(hover["contents"], {
            "kind": "markdown",
            "value": "```crank\nfn relay(n: i32) -> i32\n```\n\nInferred effects: io, trap",
        })
        help = self.client.request("textDocument/signatureHelp", {
            **document, "position": {"line": 1, "character": call + len("relay(")}})["result"]
        self.assertEqual(help["signatures"], [{
            "label": "fn relay(n: i32) -> i32",
            "parameters": [{"label": [9, 15]}],
            "documentation": {"kind": "plaintext", "value": "Inferred effects: io, trap"},
        }])
        self.assertEqual(help["activeParameter"], 0)

    def test_definition_of_a_parameter_is_its_binding(self):
        clean = self.main.read_text()
        self.open(clean)
        lines = clean.split("\n")
        use = self.position_of(lines, "lexical_stage(data) catch 1", len("lexical_stage(") + 1)
        found = self.client.request("textDocument/definition", {
            "textDocument": {"uri": self.uri}, "position": use})["result"]
        start = found[0]["range"]["start"]
        self.assertEqual(start["line"], use["line"])
        self.assertTrue(lines[start["line"]][start["character"]:].startswith("data:"))

    def test_document_symbols_list_top_level_functions(self):
        clean = self.main.read_text()
        self.open(clean)
        symbols = self.client.request("textDocument/documentSymbol", {
            "textDocument": {"uri": self.uri}})["result"]
        names = {symbol["name"]: symbol for symbol in symbols}
        self.assertIn("pipeline", names)
        self.assertEqual(names["pipeline"]["kind"], 12)
        selection = names["pipeline"]["selectionRange"]["start"]
        self.assertTrue(clean.split("\n")[selection["line"]][selection["character"]:].startswith("pipeline"))

    def test_formatting_returns_the_formatter_output(self):
        clean = self.main.read_text()
        self.open(clean)
        messy = clean.replace("fn pipeline(data: []u8)", "fn pipeline( data:[]u8 )", 1)
        self.change(2, messy)
        edits = self.client.request("textDocument/formatting", {
            "textDocument": {"uri": self.uri}, "options": {"tabSize": 4, "insertSpaces": True}})["result"]
        from crank_lang.tooling.source_formatter import format_source
        self.assertEqual(edits[0]["newText"], format_source(messy))

    def test_utf16_positions_count_astral_characters_twice(self):
        lines = LineIndex('let s = "\U0001F600"; x\n')
        offset = lines.source.index("x")
        self.assertEqual(lines.position(offset, "utf-16"), {"line": 0, "character": offset + 1})
        self.assertEqual(lines.position(offset, "utf-32"), {"line": 0, "character": offset})
        self.assertEqual(lines.offset({"line": 0, "character": offset + 1}, "utf-16"), offset)


    def test_incremental_change_edits_the_buffer_in_utf16_units(self):
        clean = self.main.read_text()
        self.open(clean)
        line = clean.split("\n").index(CLEAN)
        column = CLEAN.index("{ return") + len("{ return")
        edit = {"range": {"start": {"line": line, "character": column},
                          "end": {"line": line, "character": column}}, "text": " )"}
        self.client.notify("textDocument/didChange", {"textDocument": {"uri": self.uri, "version": 2},
                                                     "contentChanges": [edit]})
        self.assertEqual(len(self.client.diagnostics_for(self.uri)), 1)
        undo = {"range": {"start": {"line": line, "character": column},
                          "end": {"line": line, "character": column + 2}}, "text": ""}
        self.client.notify("textDocument/didChange", {"textDocument": {"uri": self.uri, "version": 3},
                                                     "contentChanges": [undo]})
        self.assertEqual(self.client.diagnostics_for(self.uri), [])

    def test_references_include_declaration_and_calls(self):
        clean = self.main.read_text()
        self.open(clean)
        lines = clean.split("\n")
        call = self.position_of(lines, "lexical_stage(data) catch 1", 2)
        found = self.client.request("textDocument/references", {
            "textDocument": {"uri": self.uri}, "position": call,
            "context": {"includeDeclaration": True}})["result"]
        starts = [(item["range"]["start"]["line"], item["range"]["start"]["character"]) for item in found]
        self.assertIn((call["line"], call["character"] - 2), starts)
        self.assertTrue(any("fn lexical_stage" in lines[line] for line, _ in starts))


    def test_rename_edits_every_use_and_refuses_a_clash(self):
        clean = self.main.read_text()
        self.open(clean)
        lines = clean.split("\n")
        use = self.position_of(lines, "mut data, byte", len("mut ") + 1)
        reply = self.client.request("textDocument/rename", {
            "textDocument": {"uri": self.uri}, "position": use, "newName": "sink"})["result"]
        edits = reply["changes"][self.uri]
        self.assertGreaterEqual(len(edits), 2)
        self.assertTrue(all(edit["newText"] == "sink" for edit in edits))
        clash = self.client.request("textDocument/rename", {
            "textDocument": {"uri": self.uri}, "position": use, "newName": "bytes"})
        self.assertIn("error", clash)



class InProcessTests(unittest.TestCase):
    SHADOWED = "fn main() -> void {\n    let x: i32 = 1\n    if true {\n        let y: i32 = 2\n        print(x + y)\n    }\n}\n"

    def test_rename_refuses_capture_by_an_inner_binding(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            path = (Path(directory) / "main.crk").resolve()
            path.write_text(self.SHADOWED)
            server = Server(io.BytesIO())
            server.handle({"method": "initialize", "params": {"capabilities": {}}})
            uri = uri_from_path(path)
            server.handle({"method": "textDocument/didOpen",
                           "params": {"textDocument": {"uri": uri, "text": self.SHADOWED}}})
            use = {"textDocument": {"uri": uri}, "position": {"line": 4, "character": 14}}
            self.assertEqual(len(server.rename({**use, "newName": "z"})["changes"][uri]), 2)
            with self.assertRaisesRegex(ValueError, "which binding"):
                server.rename({**use, "newName": "y"})


    CALLS = "fn add(a: i32, b: i32) -> i32 { return a + b }\nfn main() -> void {\n    let total: i32 = 1\n    print(add(totl, 2))\n}\n"

    def serve_text(self, directory, text):
        import io
        path = (Path(directory) / "main.crk").resolve()
        path.write_text(text)
        output = io.BytesIO()
        server = Server(output)
        server.handle({"method": "initialize", "params": {"capabilities": {}}})
        uri = uri_from_path(path)
        server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri, "text": text}}})
        return server, uri, output

    def test_save_shows_loan_locations_and_edit_clears_them(self):
        source = (ROOT / "tests/reject/view-loop-live.crk").read_text()
        with tempfile.TemporaryDirectory() as directory:
            path = (Path(directory) / "main.crk").resolve()
            uri = uri_from_path(path)
            document = {"textDocument": {"uri": uri}}
            server = Server(io.BytesIO())
            server.initialize({"capabilities": {"textDocument": {"publishDiagnostics": {"relatedInformation": True}}}})
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri, "text": source}}})
            path.write_text(source)
            server.handle({"method": "textDocument/didSave", "params": document})
            issue, = server.published[str(path)][str(path)]
            self.assertEqual(issue["code"], "E172")
            notes = issue["relatedInformation"]
            self.assertEqual([n["location"]["uri"] for n in notes], [uri] * 3)
            self.assertEqual([n["location"]["range"]["start"]["line"] for n in notes], [2, 3, 6])
            self.assertIn("Last explicit use of borrowed", notes[-1]["message"])
            server.handle({"method": "textDocument/didChange", "params": {
                **document, "contentChanges": [{"text": source.replace("data[0] = 9", "")}]}})
            self.assertEqual(server.published[str(path)][str(path)], [])

    def test_generic_loan_note_stays_in_the_branch_that_returns(self):
        source = """type Pick(comptime T: Type) { item: ref T }
fn inspect(stop: bool) {
    mut n: i32 = 1
    let p = Pick(i32) { item: ref n }
    if stop {
        n = 2
        print(p.item)
        return
    }
    print(p.item)
}
fn main() {}
"""
        with tempfile.TemporaryDirectory() as directory:
            path = (Path(directory) / "main.crk").resolve()
            uri = uri_from_path(path)
            document = {"textDocument": {"uri": uri}}
            server = Server(io.BytesIO())
            server.initialize({"capabilities": {"textDocument": {"publishDiagnostics": {"relatedInformation": True}}}})
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri, "text": source}}})
            path.write_text(source)
            server.handle({"method": "textDocument/didSave", "params": document})
            issue, = server.published[str(path)][str(path)]
            self.assertEqual((issue["code"], issue["range"]["start"]["line"]), ("E715", 5))
            notes = issue["relatedInformation"]
            self.assertEqual([n["location"]["range"]["start"]["line"] for n in notes], [2, 3, 6])
            self.assertIn("this branch", notes[-1]["message"])
            # Without the early exit the last use after the branch matters again.
            fallthrough = source.replace("        return", "")
            server.handle({"method": "textDocument/didChange", "params": {
                **document, "contentChanges": [{"text": fallthrough}]}})
            path.write_text(fallthrough)
            server.handle({"method": "textDocument/didSave", "params": document})
            issue, = server.published[str(path)][str(path)]
            last = issue["relatedInformation"][-1]
            self.assertEqual(last["location"]["range"]["start"]["line"], 9)
            self.assertNotIn("this branch", last["message"])
            fixed = source.replace("n = 2\n        print(p.item)", "print(p.item)\n        n = 2")
            server.handle({"method": "textDocument/didChange", "params": {
                **document, "contentChanges": [{"text": fixed}]}})
            path.write_text(fixed)
            server.handle({"method": "textDocument/didSave", "params": document})
            self.assertEqual(server.published[str(path)][str(path)], [])

    def test_generic_loan_note_stays_in_a_returning_match_arm(self):
        source = """type Pick(comptime T: Type) { item: ref T }
enum Action { Read, Write, Skip }
fn inspect(op: Action) {
    mut n: i32 = 1
    let p = Pick(i32) { item: ref n }
    match op {
        Action.Read {}
        ARM {
            n = 2
            print(p.item)
            return
        }
        REST
    }
    print(p.item)
}
fn main() {}
"""
        for arm, rest in (("Action.Write", "_ {}"), ("Action.Write, Action.Skip", ""), ("_", "")):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as directory:
                text = source.replace("ARM", arm).replace("REST", rest)
                path = (Path(directory) / "main.crk").resolve()
                path.write_text(text)
                uri = uri_from_path(path)
                server = Server(io.BytesIO())
                server.initialize({"capabilities": {"textDocument": {"publishDiagnostics": {"relatedInformation": True}}}})
                server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri, "text": text}}})
                server.handle({"method": "textDocument/didSave", "params": {"textDocument": {"uri": uri}}})
                issue, = server.published[str(path)][str(path)]
                self.assertEqual((issue["code"], issue["range"]["start"]["line"]), ("E715", 8))
                notes = issue["relatedInformation"]
                self.assertEqual([n["location"]["range"]["start"]["line"] for n in notes], [3, 4, 9])
                self.assertIn("this branch", notes[-1]["message"])

    def test_loan_notes_without_related_information_support(self):
        source = (ROOT / "tests/reject/view-loop-live.crk").read_text()
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            server.handle({"method": "textDocument/didSave", "params": {"textDocument": {"uri": uri}}})
            issue, = server.published[path_from_uri(uri)][path_from_uri(uri)]
            self.assertNotIn("relatedInformation", issue)
            self.assertIn("Last explicit use of borrowed", issue["message"])

    def test_retained_check_hover_uses_current_bracket_and_overlay(self):
        source = (ROOT / "tests/pass/normalized-guards.crk").read_text()
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            document = {"textDocument": {"uri": uri}}
            position = {"line": 16, "character": 45}
            query = {**document, "position": position}
            hover = server.hover(query)
            self.assertEqual(hover["range"]["start"], position)
            self.assertIn("view_guard", hover["contents"]["value"])
            self.assertIn("i + 3 < data.len", hover["contents"]["value"])
            edited = source.replace("<= data.len { return data[i + 3]", "<  data.len { return data[i + 3]")
            server.handle({"method": "textDocument/didChange", "params": {
                **document, "contentChanges": [{"text": edited}]}})
            hover = server.handle({"method": "textDocument/hover", "params": query})
            self.assertNotIn("retained", str(hover))
            self.assertIn("view_guard", str(server.hover({**document, "position": {"line": 21, "character": 37}})))

    def test_quick_fix_replaces_a_misspelled_name(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            server, uri, output = self.serve_text(directory, self.CALLS)
            raw = output.getvalue().decode()
            diagnostics = json.loads(raw[raw.index("{"):])["params"]["diagnostics"]
            actions = server.code_actions({"textDocument": {"uri": uri}, "context": {"diagnostics": diagnostics}})
            self.assertEqual(actions[0]["edit"]["changes"][uri][0]["newText"], "total")

    def test_signature_help_survives_an_unclosed_call(self):
        with tempfile.TemporaryDirectory() as directory:
            fixed = self.CALLS.replace("totl", "total")
            server, uri, _ = self.serve_text(directory, fixed)
            broken = fixed.replace("print(add(total, 2))", "print(add(total, ")
            server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": {"uri": uri}, "contentChanges": [{"text": broken}]}})
            line = broken.split("\n")[3]
            help = server.signature_help({"textDocument": {"uri": uri},
                                          "position": {"line": 3, "character": len(line)}})
            self.assertEqual(help["signatures"][0]["label"], "fn add(a: i32, b: i32) -> i32")
            self.assertNotIn("documentation", help["signatures"][0])
            self.assertEqual(help["activeParameter"], 1)

    def test_signature_help_for_incomplete_imported_read_at(self):
        source = ('import "core:fs" as files\n'
                  'fn main() { try files.read_at(mut file, // position follows the buffer, )\n'
                  '    mut data, ')
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            for index, (line, column, expected) in enumerate((
                    (1, len("fn main() { try files.read_at("), "file: mut host.FileAccess"),
                    (2, 4, "into: mut []u8"),
                    (2, len("    mut data, "), "position: u64"))):
                result = server.signature_help({"textDocument": {"uri": uri},
                                                "position": {"line": line, "character": column}})
                self.assertEqual(result["activeParameter"], index)
                entry, = result["signatures"]
                start, end = entry["parameters"][index]["label"]
                self.assertEqual(entry["label"][start:end], expected)

    def test_signature_help_ignores_nested_and_quoted_commas(self):
        source = ('fn inner(a: str, b: ref i32) -> i32 { return b }\n'
                  'fn outer(x: i32, y: mut i32) { y = x }\n'
                  'fn main() { let n = 1 mut m = 0 outer(inner(",(", ref n), mut m) }')
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            for argument, expected in (("ref n", "b: ref i32"), ("mut m)", "y: mut i32")):
                column = source.splitlines()[2].index(argument)
                result = server.signature_help({"textDocument": {"uri": uri},
                                                "position": {"line": 2, "character": column}})
                self.assertEqual(result["activeParameter"], 1)
                entry, = result["signatures"]
                start, end = entry["parameters"][1]["label"]
                self.assertEqual(entry["label"][start:end], expected)

    def test_signature_help_for_explicit_and_omitted_comptime(self):
        prefix = ("fn set(comptime T: Type, value: T, target: mut T) { target = value }\n"
                  "fn main() { mut x = 1 set(")
        cases = [
            ("i32, 2, mut x) }", 0, "comptime T: Type"),
            ("i32, 2, mut x) }", len("i32, "), "value: T"),
            ("i32, 2, mut x) }", len("i32, 2, "), "target: mut T"),
            ("2, mut x) }", len("2, "), "target: mut T"),
            ("x, mut x) }", 0, "value: T"),
            ("", 0, "comptime T: Type"),
            ("i32, ", len("i32, "), "value: T"),
            ("2, ", len("2, "), "target: mut T"),
        ]
        for tail, offset, expected in cases:
            with self.subTest(tail=tail, offset=offset), tempfile.TemporaryDirectory() as directory:
                server, uri, _ = self.serve_text(directory, prefix + tail)
                column = len(prefix.splitlines()[1]) + offset
                result = server.signature_help({"textDocument": {"uri": uri},
                                                "position": {"line": 1, "character": column}})
                entry, = result["signatures"]
                start, end = entry["parameters"][result["activeParameter"]]["label"]
                self.assertEqual(entry["label"][start:end], expected)

    def test_signature_help_preserves_trait_view_modes(self):
        source = (ROOT / "tests/pass/dyn-local.crk").read_text()
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            for call, expected in (("read_twice(item)", "x: ref dyn Read"),
                                   ("bump(dyn(Add, mut c))", "c: mut dyn Add")):
                before = source[:source.index(call) + call.index("(") + 1]
                position = {"line": before.count("\n"), "character": len(before.splitlines()[-1])}
                result = server.signature_help({"textDocument": {"uri": uri}, "position": position})
                entry, = result["signatures"]
                start, end = entry["parameters"][0]["label"]
                self.assertEqual(entry["label"][start:end], expected)

    def test_signature_help_reads_a_local_declaration_for_a_new_call(self):
        fixed = "fn sum(value: i32) -> i32 { return value }\nfn main() {}\n"
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, fixed)
            broken = fixed.replace("value: i32", "value: u32").replace("-> i32", "-> u32").replace("{}", "{ sum(")
            document = {"textDocument": {"uri": uri}}
            server.handle({"method": "textDocument/didChange", "params": {
                **document, "contentChanges": [{"text": broken}]}})
            result = server.handle({"method": "textDocument/signatureHelp", "params": {
                **document, "position": {"line": 1, "character": len("fn main() { sum(")}}})
            self.assertEqual(result["signatures"][0]["label"], "fn sum(value: u32) -> u32")

    def test_inferred_effects_are_lazy_shared_and_refreshed_with_the_buffer(self):
        from crank_lang.ir.ir import lower

        source = "fn value(n: i32) -> i32 { return n }\nfn main() -> i32 { return value(1) }\n"
        line = source.splitlines()[1]
        with tempfile.TemporaryDirectory() as directory:
            with patch("crank_lang.ir.ir.lower", wraps=lower) as lower_program:
                server, uri, _ = self.serve_text(directory, source)
                document = {"textDocument": {"uri": uri}}
                call = {**document, "position": {"line": 1, "character": line.index("value(")}}
                param = {**document, "position": {"line": 0, "character": source.index("n:")}}
                argument = {**document, "position": {"line": 1, "character": line.index("1")}}
                self.assertIn("n: i32", server.hover(param)["contents"]["value"])
                lower_program.assert_not_called()
                self.assertIn("Inferred effects: none tracked", server.hover(call)["contents"]["value"])
                documentation = server.signature_help(argument)["signatures"][0]["documentation"]
                self.assertEqual(documentation["value"], "Inferred effects: none tracked")
                lower_program.assert_called_once()

                edited = source.replace("return n", "print(n) return n", 1)
                server.handle({"method": "textDocument/didChange", "params": {
                    **document, "contentChanges": [{"text": edited}]}})
                self.assertEqual(lower_program.call_count, 1)
                self.assertIn("Inferred effects: io, trap", server.handle({"method": "textDocument/hover", "params": call})["contents"]["value"])
                self.assertEqual(lower_program.call_count, 2)

    def test_inferred_effects_reuse_permission_lowering(self):
        from crank_lang.ir.ir import lower

        source = "fn main() { print(1) }\n"
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
            with patch("crank_lang.ir.ir.lower", wraps=lower) as lower_program:
                server, uri, _ = self.serve_text(directory, source)
                lower_program.assert_called_once()
                hover = server.hover({"textDocument": {"uri": uri},
                                      "position": {"line": 0, "character": 4}})
                self.assertIn("Inferred effects: io, trap", hover["contents"]["value"])
                lower_program.assert_called_once()

    def test_completion_offers_locals_and_declarations(self):
        with tempfile.TemporaryDirectory() as directory:
            fixed = self.CALLS.replace("totl", "total")
            server, uri, _ = self.serve_text(directory, fixed)
            line = fixed.split("\n")[3]
            reply = server.completion({"textDocument": {"uri": uri},
                                       "position": {"line": 3, "character": line.index("total") + 2}})
            self.assertEqual([item["label"] for item in reply["items"]], ["total"])
            reply = server.completion({"textDocument": {"uri": uri},
                                       "position": {"line": 3, "character": line.index("add")}})
            self.assertEqual({item["label"] for item in reply["items"]}, {"add", "main", "total"})


    POINT = ("type Point { x: i32, y: i32 }\nfn norm(p: Point) -> i32 { return p.x + p.y }\n"
             "fn main() -> void {\n    let p: Point = Point { x: 1, y: 2 }\n    print(norm(p))\n}\n")

    def test_hover_and_definition_of_a_type_name(self):
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, self.POINT)
            column = self.POINT.split("\n")[1].index("Point") + 1
            at = {"textDocument": {"uri": uri}, "position": {"line": 1, "character": column}}
            self.assertIn("type Point { x: i32, y: i32 }", server.hover(at)["contents"]["value"])
            self.assertEqual(server.definition(at)[0]["range"]["start"], {"line": 0, "character": 5})

    def test_short_closure_shows_its_inferred_signature(self):
        source = ('type Point { x: i32 }\nfn run(p: ref Point, f: ref fn(ref Point, i32) -> bool) -> bool { return f(p, 1) }\n'
                  'fn main() { let k: i32 = 2 let q = Point { x: 1 } print(run(ref q, fn [copy k](a, b) { return a.x < b + k })) }\n')
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            line = source.split("\n")[2]

            def hover(text):
                return server.hover({"textDocument": {"uri": uri}, "position": {"line": 2, "character": line.index(text) + 1}})["contents"]["value"]
            self.assertIn("fn [copy k](a: ref Point, b: i32) -> bool", hover("fn [copy"))
            self.assertIn("a: ref Point", hover("a, b)"))

    def test_try_in_a_test_shows_nothing_generated(self):
        source = ('error Error { Bad = "bad" }\n\nfn read(word: []u8) -> Error!u8 { if word == "go" { return \'g\' } fail Error.Bad }\n'
                  'test "reads" { let first = try read("go") assert_equal(first, \'g\') }\n')
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            document = {"textDocument": {"uri": uri}}
            line = source.split("\n")[3]
            self.assertIsNone(server.hover({**document, "position": {"line": 3, "character": line.index("try") + 1}}))
            self.assertEqual([s["name"] for s in server.document_symbols(document)], ["Error", "read"])
            hints = server.inlay_hints({**document, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 4, "character": 0}}})
            self.assertEqual([(h["position"], h["label"]) for h in hints],
                             [({"line": 3, "character": line.index("first") + 5}, ": u8")])

    def test_workspace_symbols_and_folding(self):
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, self.POINT)
            names = {symbol["name"] for symbol in server.workspace_symbols({"query": "o"})}
            self.assertEqual(names, {"Point", "norm"})
            self.assertEqual(server.folding_ranges({"textDocument": {"uri": uri}}),
                             [{"startLine": 2, "endLine": 4}])

    def test_semantic_tokens_classify_resolved_names(self):
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, self.POINT)
            data = server.semantic_tokens({"textDocument": {"uri": uri}})["data"]
            lines, decoded, line, column = self.POINT.split("\n"), [], 0, 0
            for index in range(0, len(data), 5):
                delta_line, delta_column, length, kind, modifiers = data[index:index + 5]
                line += delta_line
                column = column + delta_column if delta_line == 0 else delta_column
                decoded.append((lines[line][column:column + length], kind, modifiers))
            self.assertIn(("Point", 3, 1), decoded)
            self.assertIn(("norm", 0, 0), decoded)
            self.assertIn(("x", 2, 0), decoded)


    def test_rename_from_an_imported_module_edits_its_importer(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            workload = copy_workload(directory)
            main, evaluator = (workload / "main.crk").resolve(), (workload / "evaluator.crk").resolve()
            server = Server(io.BytesIO())
            server.handle({"method": "initialize", "params": {"capabilities": {}}})
            for path in (main, evaluator):
                server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {
                    "uri": uri_from_path(path), "text": path.read_text()}}})
            lines = evaluator.read_text().split("\n")
            line = next(i for i, text in enumerate(lines) if "fn evaluate(" in text)
            reply = server.rename({"textDocument": {"uri": uri_from_path(evaluator)},
                                   "position": {"line": line, "character": lines[line].index("evaluate") + 1},
                                   "newName": "evaluate_all"})
            self.assertEqual(len(reply["changes"][uri_from_path(evaluator)]), 1)
            self.assertEqual(len(reply["changes"][uri_from_path(main)]), 2)   # import list and call


    def test_field_definition_and_rename_cover_constructions(self):
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, self.POINT)
            lines = self.POINT.split("\n")
            use = {"textDocument": {"uri": uri}, "position": {"line": 1, "character": lines[1].index("p.x") + 2}}
            self.assertEqual(server.definition(use)[0]["range"]["start"], {"line": 0, "character": 13})
            edits = server.rename({**use, "newName": "left"})["changes"][uri]
            starts = sorted((edit["range"]["start"]["line"], edit["range"]["start"]["character"]) for edit in edits)
            self.assertEqual(starts, [(0, 13), (1, lines[1].index("p.x") + 2), (3, lines[3].index("x: 1"))])


    SHAPES = ("enum Shape { Dot, Size(i32) }\nfn area(s: Shape) -> i32 {\n    match s {\n"
              "        Shape.Dot { return 0 }\n        Shape.Size(n) { return n }\n    }\n}\n"
              "fn main() -> void {\n    print(area(Shape.Size(3)))\n}\n")

    def test_variant_rename_edits_arms_and_constructors(self):
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, self.SHAPES)
            lines = self.SHAPES.split("\n")
            declared = {"textDocument": {"uri": uri}, "position": {"line": 0, "character": lines[0].index("Size") + 1}}
            edits = server.rename({**declared, "newName": "Scale"})["changes"][uri]
            starts = sorted((edit["range"]["start"]["line"], edit["range"]["start"]["character"]) for edit in edits)
            self.assertEqual(starts, [(0, lines[0].index("Size")), (4, lines[4].index("Size")),
                                      (8, lines[8].index("Size"))])


    def test_variant_fields_hover_and_definition(self):
        text = ("enum Shape { Dot, Rect { w: i32, h: i32 } }\nfn area(s: Shape) -> i32 {\n    match s {\n"
                "        Shape.Dot { return 0 }\n        Shape.Rect { w, h: high } { return w * high }\n    }\n}\n"
                "fn main() -> void {\n    print(area(Shape.Rect { w: 3, h: 4 }))\n}\n")
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            lines = text.split("\n")
            def at(line, spelling):
                return {"textDocument": {"uri": uri}, "position": {"line": line, "character": lines[line].index(spelling)}}
            field_w, field_h = lines[0].index("w: i32"), lines[0].index("h: i32")
            for place, column in ((at(4, "w, h"), field_w), (at(4, "h: high"), field_h),
                                  (at(8, "w: 3"), field_w), (at(8, "h: 4"), field_h)):
                self.assertEqual(server.definition(place)[0]["range"]["start"], {"line": 0, "character": column})
            self.assertIn("h: i32", server.hover(at(4, "h: high"))["contents"]["value"])
            self.assertIn("high: i32", server.hover(at(4, "high }"))["contents"]["value"])
            self.assertEqual(server.definition(at(4, "high }"))[0]["range"]["start"]["character"], lines[4].index("high"))
            self.assertIn("Rect { w: i32, h: i32 }", server.hover(at(0, "Shape"))["contents"]["value"])
            self.assertIn("Rect { w: i32, h: i32 }", server.hover(at(0, "Rect"))["contents"]["value"])
            symbols = server.document_symbols({"textDocument": {"uri": uri}})
            self.assertEqual([symbol["name"] for symbol in symbols], ["Shape", "area", "main"])
            body = {"textDocument": {"uri": uri}, "position": {"line": 4, "character": lines[4].index("high }") + 2}}
            labels = [item["label"] for item in server.completion(body)["items"]]
            self.assertIn("high", labels)

    def test_field_rename_refuses_to_rebind_a_shorthand_pattern(self):
        shape = ("enum Shape { Dot, Rect { w: i32, h: i32 } }\nfn area(s: Shape, PARAM: i32) -> i32 {\n    match s {\n"
                 "        Shape.Dot { return PARAM }\n        Shape.Rect { PATTERN } { return USE * 2 }\n    }\n}\n"
                 "fn main() -> void {\n    print(area(Shape.Rect { w: 3, h: 4 }, 1))\n}\n")
        point = ("type Rect { w: i32, h: i32 }\nconst PARAM: i32 = 9\nfn area(r: Rect) -> i32 {\n"
                 "    let Rect { PATTERN } = r\n    return USE * 2\n}\n"
                 "fn main() -> void {\n    print(area(Rect { w: 3, h: 4 }) + PARAM)\n}\n")
        cases = (("other", "w, h: high", "w", "checker errors"),  # the use is left without a binding
                 ("w", "w, h: high", "w", "which binding"),       # the use would read the outer w
                 ("width", "w, h: high", "width", "which binding"),  # the field would capture the use
                 ("width", "w: w, h: high", "w", None), ("other", "w: wide, h: high", "wide", None))
        for text in (shape, point):
            for outer, pattern, use, refusal in cases:
                source = text.replace("PARAM", outer).replace("PATTERN", pattern).replace("USE", use)
                with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                    server, uri, _ = self.serve_text(directory, source)
                    lines = source.split("\n")
                    place = {"textDocument": {"uri": uri}, "newName": "width",
                             "position": {"line": 0, "character": lines[0].index("w: i32")}}
                    if refusal:
                        with self.assertRaisesRegex(ValueError, refusal): server.rename(place)
                        continue
                    edits = server.rename(place)["changes"][uri]
                    starts = {(edit["range"]["start"]["line"], edit["range"]["start"]["character"]) for edit in edits}
                    self.assertEqual(starts, {(number, line.index(mark)) for number, line in enumerate(lines)
                                              for mark in ("w: i32", pattern, "w: 3") if mark in line})

    def test_rename_expands_a_shorthand_field(self):
        text = ("type Point { x: i32, y: i32 }\nfn make(x: i32) -> Point {\n    let y = x\n    return Point { x, // x:\n"
                "        y }\n}\nfn main() -> void {\n    let x = 4\n    print(Point { y: x, x }.y)\n    print(make(x).x)\n}\n")
        def renamed(line, column, name):
            with tempfile.TemporaryDirectory() as directory:
                server, uri, _ = self.serve_text(directory, text)
                edits = server.rename({"textDocument": {"uri": uri}, "position": {"line": line, "character": column},
                                       "newName": name})["changes"][uri]
            lines = text.split("\n")
            for edit in sorted(edits, key=lambda edit: (-edit["range"]["start"]["line"], -edit["range"]["start"]["character"])):
                start, end = edit["range"]["start"], edit["range"]["end"]
                row = lines[start["line"]]
                lines[start["line"]] = row[:start["character"]] + edit["newText"] + row[end["character"]:]
            return "\n".join(lines)
        lines = text.split("\n")
        shorthand = lines[3].index("{ x") + 2
        parameter = (text.replace("make(x: i32)", "make(width: i32)").replace("let y = x", "let y = width")
                     .replace("{ x, //", "{ x: width, //"))
        # The variable, from its declaration and from the shorthand itself.
        self.assertEqual(renamed(1, lines[1].index("x:"), "width"), parameter)
        self.assertEqual(renamed(3, shorthand, "width"), parameter)
        # The field, from its declaration.
        self.assertEqual(renamed(0, lines[0].index("x:"), "left"),
                         text.replace("Point { x: i32", "Point { left: i32").replace("{ x, //", "{ left: x, //")
                         .replace("y: x, x }", "y: x, left: x }").replace("make(x).x", "make(x).left"))
        self.assertEqual(renamed(2, lines[2].index("y"), "high"),
                         text.replace("let y", "let high").replace("        y }", "        y: high }"))

    def test_short_forms_together(self):
        from crank_lang.tooling.source_formatter import format_source
        text = (Path(__file__).parent / "pass/syntax-mix.crk").read_text()
        self.assertEqual(format_source(text), text)
        lines = text.split("\n")
        with tempfile.TemporaryDirectory() as directory:
            server, uri, output = self.serve_text(directory, text)
            self.assertIn(b'"diagnostics":[]', output.getvalue().replace(b" ", b""))
            row = next(n for n, line in enumerate(lines) if line.startswith("fn labelled("))
            at = {"textDocument": {"uri": uri}, "position": {"line": row, "character": lines[row].index("level")}}
            edits = server.rename({**at, "newName": "rank"})["changes"][uri]
            self.assertEqual(sorted((edit["range"]["start"]["line"], edit["newText"]) for edit in edits),
                             [(row, "level: rank"), (row, "rank")])
            unit = next(n for n, line in enumerate(lines) if "repeat Level.Info" in line)
            found = server.definition({**at, "position": {"line": unit, "character": lines[unit].index("Info") + 1}})
            declared = next(n for n, line in enumerate(lines) if line.startswith("enum Level"))
            self.assertEqual(found[0]["range"]["start"], {"line": declared, "character": lines[declared].index("Info")})

    def test_control_forms_beside_short_forms(self):
        from crank_lang.tooling.source_formatter import format_source
        for name in ("syntax-mix-control", "level-report"):
            text = (Path(__file__).parent / f"pass/{name}.crk").read_text()
            self.assertEqual(format_source(text), text)
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                server, uri, output = self.serve_text(directory, text)
                self.assertIn(b'"diagnostics":[]', output.getvalue().replace(b" ", b""))
                lines = text.split("\n")
                row = next(n for n, line in enumerate(lines) if "fail Fault.Odd" in line or "fail LineError.BadLevel" in line)
                variant = lines[row].split("fail ")[1].split()[0].split(".")[1]
                found = server.definition({"textDocument": {"uri": uri}, "position": {
                    "line": row, "character": lines[row].index("." + variant) + 2}})
                declared = next(n for n, line in enumerate(lines) if variant + " = " in line)
                self.assertEqual(found[0]["range"]["start"], {"line": declared, "character": lines[declared].index(variant)})

    def test_rename_of_a_shorthand_variable_still_refuses_capture(self):
        text = ("type Point { x: i32 }\nfn make(x: i32) -> Point {\n    let z = 1\n    if z == 1 {\n        return Point { x }\n    }\n"
                "    return Point { x: z }\n}\nfn main() -> void { print(make(1).x) }\n")
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            place = {"textDocument": {"uri": uri}, "position": {"line": 1, "character": text.split("\n")[1].index("x:")}}
            with self.assertRaises(ValueError): server.rename({**place, "newName": "z"})
            self.assertEqual(len(server.rename({**place, "newName": "w"})["changes"][uri]), 2)

    def test_a_caught_error_resolves_to_its_catch(self):
        text = ("error E { A }\nfn f() -> E!i32 { fail E.A }\nfn g(e: E) -> i32 { return 1 }\n"
                "fn main() -> i32 {\n    let x = f() catch |bad| g(bad)\n"
                "    let y = f() catch |bad| { return g(bad) }\n    return x + y\n}\n")
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            for line in (4, 5):
                row = text.split("\n")[line]
                found = server.definition({"textDocument": {"uri": uri}, "position": {
                    "line": line, "character": row.rindex("bad")}})
                self.assertEqual(found[0]["range"]["start"], {"line": line, "character": row.index("bad")})

    def test_a_range_loop_index_resolves_to_its_declaration(self):
        text = "fn f(n: i32) -> i32 {\n    mut sum = 0\n    for at in 0..n + 1 {\n        sum += at\n    }\n    return sum\n}\nfn main() {}\n"
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            use = {"textDocument": {"uri": uri}, "position": {"line": 3, "character": 15}}
            self.assertEqual(server.definition(use)[0]["range"]["start"], {"line": 2, "character": 8})
            self.assertEqual(len(server.rename({**use, "newName": "row"})["changes"][uri]), 2)
            hints = server.inlay_hints({"textDocument": {"uri": uri}, "range": {
                "start": {"line": 2, "character": 0}, "end": {"line": 3, "character": 0}}})
            self.assertEqual([hint["label"] for hint in hints], [": i32"])

    def test_inlay_hints_show_only_inferred_binding_types(self):
        text = "fn main() -> void {\n    let total = 1 + 2\n    let named: i32 = 3\n    print(total + named)\n}\n"
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            hints = server.inlay_hints({"textDocument": {"uri": uri}, "range": {
                "start": {"line": 0, "character": 0}, "end": {"line": 5, "character": 0}}})
            self.assertEqual([(hint["position"], hint["label"]) for hint in hints],
                             [({"line": 1, "character": 13}, ": i32")])


    def test_type_rename_edits_annotations_returns_and_constructions(self):
        text = ("type Point { x: i32, y: i32 }\nfn origin() -> Point { return Point { x: 0, y: 0 } }\n"
                "fn main() -> void {\n    let p: Point = origin()\n    print(p.x)\n}\n")
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            declared = {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 6}}
            edits = server.rename({**declared, "newName": "Spot"})["changes"][uri]
            starts = sorted((edit["range"]["start"]["line"], edit["range"]["start"]["character"]) for edit in edits)
            self.assertEqual(starts, [(0, 5), (1, 15), (1, 30), (3, 11)])


    def test_completion_skips_bindings_of_closed_blocks(self):
        text = ("fn main() -> void {\n    if true {\n        let inner: i32 = 1\n        print(inner)\n    }\n"
                "    for item in [2]i32 {1, 2} { print(item) }\n    let outer: i32 = 2\n    print(outer)\n}\n")
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            reply = server.completion({"textDocument": {"uri": uri}, "position": {"line": 7, "character": 10}})
            labels = {item["label"] for item in reply["items"]}
            self.assertIn("outer", labels)
            self.assertNotIn("inner", labels)
            self.assertNotIn("item", labels)
            reply = server.completion({"textDocument": {"uri": uri}, "position": {"line": 3, "character": 14}})
            self.assertIn("inner", {item["label"] for item in reply["items"]})

    def test_completion_reuses_checked_field_sites(self):
        cases = [
            ('type Pick { value: i32, other: i32 }\n'
             'fn main() { let row = Pick { value: 4, other: 2 } print(row.value) }',
             ["other: i32", "value: i32"]),
            ('type Pick(comptime T: Type) { value: ref T, other: i32 }\n'
             'fn main() { let n = 4 let row = Pick(i32) { value: ref n, other: 2 } print(row.value) }',
             ["other: i32", "value: ref i32"]),
        ]
        for text, expected in cases:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                server, uri, _ = self.serve_text(directory, text)
                start = text.splitlines()[1].index(".value") + 1
                with patch("crank_lang.tooling.lsp_server.OverlayLoader.check") as check:
                    for offset, wanted in [(0, expected), (1, expected[1:]), (5, expected[1:])]:
                        position = {"line": 1, "character": start + offset}
                        reply = server.completion({"textDocument": {"uri": uri}, "position": position})
                        self.assertEqual([item["detail"] for item in reply["items"]], wanted)
                    check.assert_not_called()

    def test_completion_uses_imported_field_site_and_hides_private_fields(self):
        text = ('import "project:worker"\ntype Row { value: i32, local: bool }\n'
                'fn main() { let row = worker.make() print(row.value) }')
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "worker.crk").write_text(
                "module worker\npub type Row { value: i32, private hidden: bool }\n"
                "pub fn make() -> Row { return Row { value: 1, hidden: true } }\n")
            server, uri, _ = self.serve_text(directory, text)
            position = {"line": 2, "character": text.splitlines()[2].index(".value") + 1}
            with patch("crank_lang.tooling.lsp_server.OverlayLoader.check") as check:
                reply = server.completion({"textDocument": {"uri": uri}, "position": position})
                check.assert_not_called()
            self.assertEqual([item["detail"] for item in reply["items"]], ["value: i32"])

    def test_nested_borrowed_field_beats_same_named_import(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "child.crk").write_text(
                "module child\npub type Child { value: i32, private hidden: bool }\n"
                "pub fn make() -> Child { return Child { value: 1, hidden: true } }\n")
            prefix = ('import "project:child"\ntype Parent { child: ref child.Child }\n'
                      'fn main() { let n = child.make() let row = Parent { child: ref n } print(')

            def complete(server, uri, before):
                position = {"line": before.count("\n"), "character": len(before.split("\n")[-1])}
                reply = server.completion({"textDocument": {"uri": uri}, "position": position})
                return [item["label"] for item in reply["items"]]

            for access in ("row.child.", "row. // nested\n child. "):
                before = prefix + access
                server, uri, _ = self.serve_text(directory, before + "value) }")
                with patch("crank_lang.tooling.lsp_server.OverlayLoader.check") as check:
                    self.assertEqual(complete(server, uri, before.rstrip()), ["value"])
                    self.assertEqual(complete(server, uri, before + "v"), ["value"])
                    self.assertEqual(complete(server, uri, prefix.split("make()")[0]), ["Child", "make"])
                    check.assert_not_called()
                server, uri, output = self.serve_text(directory, before + ") }")
                previous = output.getvalue()
                self.assertEqual(complete(server, uri, before), ["value"])
                self.assertEqual(output.getvalue(), previous)

    def test_completion_disambiguates_shared_generic_field_site(self):
        text = ('type Box(comptime T: Type) { value: T }\n'
                'fn main() { let a = Box(i32) { value: 1 } let b = Box(bool) { value: true } '
                'print(a.value, b.value) }')
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            for name, ty in [("a", "i32"), ("b", "bool")]:
                position = {"line": 1, "character": text.splitlines()[1].index(name + ".value") + 2}
                reply = server.completion({"textDocument": {"uri": uri}, "position": position})
                self.assertEqual([item["detail"] for item in reply["items"]], ["value: " + ty])

    def test_completion_resolves_incomplete_record_fields(self):
        cases = [
            ('import "core:bytes"\nimport "core:option"\n'
             "fn main() { match bytes.split_once(\"a=b\", '=') { "
             "option.Option.Some(parts) { print(parts.|) } option.Option.None {} } }",
             ["left: []u8", "right: []u8"]),
            ("type Pick(comptime T: Type) { value: ref T, other: i32 }\n"
             "fn main() { let n = 4 let row = Pick(i32) { value: ref n, other: 2 } print(row.v|) }",
             ["value: ref i32"]),
            ('import "core:map"\nfn main() -> map.Error!void { mut heap = system_allocator() '
             'mut totals = try map.new(u32, mut heap, 1) print(totals.|) }', []),
            ('import "core:map"\ntype Count { number: u32 }\n'
             'fn main() -> map.Error!void { mut heap = system_allocator() '
             'mut totals = try map.new(Count, mut heap, 1) '
             'let entry = mut try map.get_or_add(mut totals, "blue", Count { number: 0 }) '
             'entry.n| += 4 }', ["number: u32"]),
        ]
        for marked, expected in cases:
            with self.subTest(marked=marked), tempfile.TemporaryDirectory() as directory:
                prefix, suffix = marked.split("|")
                server, uri, out = self.serve_text(directory, prefix + suffix)
                before = out.getvalue()
                position = {"line": prefix.count("\n"), "character": len(prefix.split("\n")[-1])}
                reply = server.completion({"textDocument": {"uri": uri}, "position": position})
                self.assertEqual([item["detail"] for item in reply["items"]], expected)
                self.assertEqual(out.getvalue(), before)
                self.assertEqual(list(server.documents.values()), [prefix + suffix])

    def test_hover_mutable_map_entry(self):
        text = ('import "core:map"\nfn main() -> map.Error!void { mut heap = system_allocator() '
                'mut totals = try map.new(u32, mut heap, 1)\n'
                'let total = mut try map.get_or_add(mut totals, "blue", 0)\ntotal += 4\n}')
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)

            def hover(line, name):
                position = {"line": line, "character": text.splitlines()[line].index(name)}
                return server.hover({"textDocument": {"uri": uri}, "position": position})["contents"]["value"]

            signature = hover(2, "get_or_add")
            self.assertIn("map: mut Map(V)", signature)
            self.assertIn("-> Error!mut V", signature)
            self.assertIn("total: mut u32", hover(2, "total"))
            self.assertIn("total: mut u32", hover(3, "total"))

    def test_completion_offers_members_of_a_qualified_import(self):
        text = 'import "core:views" as v\nfn main() -> void {\n    v.\n}\n'
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, text)
            reply = server.completion({"textDocument": {"uri": uri}, "position": {"line": 2, "character": 6}})
            labels = {item["label"] for item in reply["items"]}
            self.assertIn("take", labels)
            reply = server.completion({"textDocument": {"uri": uri}, "position": {"line": 2, "character": 4}})
            self.assertNotIn("take", {item["label"] for item in (reply or {"items": []})["items"]})


    def test_references_reuse_line_index_until_the_document_changes(self):
        source = ("fn helper(x: i32) -> i32 { return x }\n"
                  "fn first() -> i32 { return helper(1) }\n"
                  "fn second() -> i32 { return helper(2) }\n")
        with tempfile.TemporaryDirectory() as directory:
            server, uri, _ = self.serve_text(directory, source)
            document = {"uri": uri}
            use = {"textDocument": document, "position": {"line": 0, "character": 4}}

            with patch("crank_lang.tooling.lsp_server.LineIndex", wraps=LineIndex) as line_index:
                before = server.references(use)
                self.assertEqual([item["range"]["start"]["line"] for item in before], [0, 1, 2])
                self.assertEqual(server.references(use), before)
                self.assertEqual(line_index.call_count, 1)

                server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": document, "contentChanges": [{"text": "\n" + source}]}})
                use["position"]["line"] = 1
                after = server.references(use)
                self.assertEqual([item["range"]["start"]["line"] for item in after], [1, 2, 3])
                self.assertEqual(line_index.call_count, 2)

    def test_references_scan_unopened_project_files(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            workload = copy_workload(directory)
            main, evaluator = (workload / "main.crk").resolve(), (workload / "evaluator.crk").resolve()
            server = Server(io.BytesIO())
            server.handle({"method": "initialize", "params": {"capabilities": {}, "rootUri": uri_from_path(workload)}})
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {
                "uri": uri_from_path(evaluator), "text": evaluator.read_text()}}})
            lines = evaluator.read_text().split("\n")
            line = next(i for i, text in enumerate(lines) if "fn evaluate(" in text)
            found = server.references({"textDocument": {"uri": uri_from_path(evaluator)},
                                       "position": {"line": line, "character": lines[line].index("evaluate") + 1},
                                       "context": {"includeDeclaration": True}})
            self.assertIn(uri_from_path(main), {location["uri"] for location in found})
            self.assertNotIn(str(main), server.analyses)   # scanned files stay out of the open state


    def test_rename_edits_unopened_importers(self):
        import io
        with tempfile.TemporaryDirectory() as directory:
            workload = copy_workload(directory)
            main, evaluator = (workload / "main.crk").resolve(), (workload / "evaluator.crk").resolve()
            server = Server(io.BytesIO())
            server.handle({"method": "initialize", "params": {"capabilities": {}, "rootUri": uri_from_path(workload)}})
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {
                "uri": uri_from_path(evaluator), "text": evaluator.read_text()}}})
            lines = evaluator.read_text().split("\n")
            line = next(i for i, text in enumerate(lines) if "fn evaluate(" in text)
            reply = server.rename({"textDocument": {"uri": uri_from_path(evaluator)},
                                   "position": {"line": line, "character": lines[line].index("evaluate") + 1},
                                   "newName": "evaluate_all"})
            self.assertEqual(len(reply["changes"][uri_from_path(main)]), 2)   # import list and call


if __name__ == "__main__":
    unittest.main()

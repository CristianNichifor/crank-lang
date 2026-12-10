import sys
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmark_lsp import BROKEN, CLEAN, Client, copy_workload
from lsp_server import uri_from_path


class LanguageServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.workload = copy_workload(self.directory.name)
        self.main = (self.workload / "main.uni").resolve()
        self.uri = uri_from_path(self.main)
        self.client = Client()

    def tearDown(self):
        if self.client.process.poll() is None:
            self.client.process.kill()
            self.client.process.wait()
        self.client.process.stdin.close()
        self.client.process.stdout.close()
        self.directory.cleanup()

    def open(self, text):
        reply = self.client.request("initialize", {"processId": None, "capabilities": {}})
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
        evaluator = (self.workload / "evaluator.uni").resolve()
        self.assertEqual(imported[0]["uri"], uri_from_path(evaluator))
        start = imported[0]["range"]["start"]
        self.assertTrue(evaluator.read_text().split("\n")[start["line"]][start["character"]:].startswith("evaluate"))


if __name__ == "__main__":
    unittest.main()

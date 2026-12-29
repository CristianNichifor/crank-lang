"""Record labels must bind to the right declaration across project files."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import Server, SymbolIndex


class RecordLabels(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.model, self.main = root / "model.crk", root / "main.crk"
        self.model.write_text("pub type Inner { value: i32 }\n"
                              "pub type Pick(comptime T: Type) { child: Inner, value: ref T }\n")
        self.server = Server(io.BytesIO())
        self.server.handle({"method": "initialize", "params": {"rootUri": root.as_uri()}})

    def open(self, fields):
        self.main.write_text("import model.{Inner, Pick}\n"
                             "fn main() {\n"
                             "    let n = 4\n"
                             "    let row = Pick(i32) {\n" + fields +
                             "    }\n"
                             "    print(row.value)\n"
                             "}\n")
        for path in (self.main, self.model):
            self.server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {
                "uri": path.as_uri(), "text": path.read_text()}}})

    def at(self, line, mark="value"):
        column = self.main.read_text().splitlines()[line].index(mark)
        return {"textDocument": {"uri": self.main.as_uri()}, "position": {"line": line, "character": column}}

    def check_rename(self, line, use):
        site, = self.server.definition(self.at(line))
        self.assertEqual(site["uri"], self.model.as_uri())
        self.assertEqual(site["range"]["start"]["line"], 1)
        edits = self.server.rename({**self.at(use), "newName": "item"})["changes"]
        self.assertEqual([x["range"]["start"] for x in edits[self.main.as_uri()]],
                         [self.at(line)["position"], self.at(use)["position"]])
        self.assertEqual(len(edits[self.model.as_uri()]), 1)
        self.assertEqual(edits[self.model.as_uri()][0]["range"], site["range"])

    def test_comments_before_and_after_a_reference_label(self):
        self.open("        // value: not a field\n"
                  "        value: // value: still not a field\n"
                  "            ref n, child: Inner { value: 1 }\n")
        self.assertFalse(self.server.definition(self.at(4)))
        self.check_rename(5, 8)

    def test_nested_label_with_same_name_belongs_to_inner_record(self):
        self.open("        child: Inner { value: 1 },\n"
                  "        value: ref n\n")
        site, = self.server.definition(self.at(4))
        self.assertEqual(site["range"]["start"]["line"], 0)
        self.check_rename(5, 7)

    def test_label_separated_from_colon_by_a_long_comment(self):
        self.open("        value // " + "x" * 4200 + "\n"
                  "            : // value: not a field\n"
                  "            ref n, child: Inner { value: 1 }\n")
        self.assertFalse(self.server.definition(self.at(5)))
        self.check_rename(4, 8)

    def test_unambiguous_labels_do_not_relex_a_large_prefix(self):
        text = "Pick(i32) { // description\n" + " " * 4200 + "value: ref n }"
        with patch("crank_lang.frontend.frontend.lex", side_effect=AssertionError):
            self.assertEqual(SymbolIndex._initializer_label(text, 0, text.index("ref"), "value"),
                             text.index("value"))

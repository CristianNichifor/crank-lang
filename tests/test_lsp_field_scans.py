"""Find record labels without rescanning the enclosing record or function."""
import io
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.tooling import lsp_server
from crank_lang.tooling.lsp_server import Server, SymbolIndex


class TrackedSource(str):
    sliced = 0

    def __getitem__(self, key):
        value = super().__getitem__(key)
        if isinstance(key, slice):
            self.sliced += len(value)
        return value


class FieldScans(unittest.TestCase):
    def test_explicit_and_shorthand_fields_do_not_copy_or_search_the_prefix(self):
        names = [f"field{i}" for i in range(64)]
        text = TrackedSource(" " * 4096 + "Row { " + ", ".join(f"{name}: item" for name in names) + " }")
        index = SymbolIndex({"main": text})

        def token(name, at):
            return Token("id", name, at, at + len(name), 1, at + 1, "main")

        with patch.object(lsp_server, "re", wraps=re) as regex:
            for name in names:
                start = text.index(name + ":")
                field = Node("field", token(name, start), name)
                value = token("item", start + len(name) + 2)
                index.initializer(token("Row", 4096), name, field, Ty("i32"), value)
                index.pattern_field(value, name, field, Ty("i32"))
                index.pattern_field(field.token, name, field, Ty("i32"))
                for at, end, _, _ in index.occurrences["main"][-3:]:
                    self.assertEqual((at, end), (start, start + len(name)))
        self.assertEqual((text.sliced, regex.search.call_count, regex.compile.call_count), (0, 0, 0))

    def test_pattern_spacing_and_window_match_the_original_search(self):
        for prefix in ("x: ", "x \r\n :\t", "λx:", "ax: ", "_x : ", "x::", "x: // x\n", "",
                       "x:" + " " * 4094, "x:" + " " * 4095):
            text = prefix + "binding"
            binding = Token("id", "binding", len(prefix), len(text), 1, 1, "main")
            field = Node("field", Token("id", "x", 0, 1, 1, 1, "other"), "x")
            index = SymbolIndex({"main": text, "other": "x"})
            index.pattern_field(binding, "x", field, Ty("i32"))
            match = re.search(r"\b(x)\s*:\s*\Z", prefix[-4096:])
            start = len(prefix) - (len(match.group()) if match else 0)
            self.assertEqual(index.occurrences["main"][0][:2], (start, start + 1))

    def test_value_tokens_inside_expressions_and_after_comments(self):
        for text, value in (("Point { x: 2 + 5 }", "+"),
                            ("Point { x: // x: \n 5 }", "5"),
                            ("Point { y: Point { x: 1 }, x: 2 * 3 }", "*")):
            expected = text.index("x:") if "//" in text else text.rindex("x:")
            self.assertEqual(SymbolIndex._initializer_label(text, 0, text.index(value), "x"), expected)

    def test_variant_label_after_open_fault_and_undo(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "crank.toml").write_text("")
            path = root / "main.crk"
            text = ('import "core:bytes"\nenum Shape { Rect { w: i32, h: i32 } }\n'
                    'fn area(s: Shape) -> i32 {\n'
                    '    match s { Shape.Rect { w, h: high } { return w * high } }\n'
                    '}\nfn main() { print(area(Shape.Rect { w: 3, h: 4 })) }\n')
            path.write_text(text)
            doc = {"uri": path.as_uri()}
            server, fresh = Server(io.BytesIO()), Server(io.BytesIO(), stores=0)
            for i, current in enumerate((text, text.replace("h: 4", "h: false"), text)):
                for instance in (server, fresh):
                    if i:
                        instance.handle({"method": "textDocument/didChange", "params": {
                            "textDocument": doc, "contentChanges": [{"text": current}]}})
                    else:
                        instance.handle({"method": "textDocument/didOpen", "params": {
                            "textDocument": {**doc, "text": current}}})
                self.assertEqual(server.published, fresh.published)
                self.assertEqual(bool(server.published[str(path)][str(path)]), i == 1)
                if i == 1:
                    continue
                for line in (3, 5):
                    position = {"line": line, "character": current.splitlines()[line].index("h:")}
                    for method in ("hover", "definition", "references"):
                        request = {"method": "textDocument/" + method, "params": {
                            "textDocument": doc, "position": position}}
                        expected = fresh.handle(request)
                        self.assertTrue(expected)
                        self.assertEqual(server.handle(request), expected)

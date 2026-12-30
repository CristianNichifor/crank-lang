"""The editor can erase the type only when the checker rebuilds the same reserve."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_server import LineIndex, Server


ROOT = Path(__file__).resolve().parents[1]
HEADER = 'import "base:mem"\nfn run(heap: mut Allocator) -> mem.Error!void {\n'


class ReserveActions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name).resolve() / "main.crk"
        self.file.touch()

    def open(self, source, file=None):
        self.server = Server(io.BytesIO())
        self.path = file or self.file
        self.doc = {"uri": self.path.as_uri()}
        self.server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**self.doc, "text": source}}})

    def actions(self, call, *, cursor=False, only="refactor.rewrite"):
        text = self.server.documents[str(self.path)]
        start = text.index(call)
        end = start + len(call)
        if cursor:
            start = end = start + call.index("(") + 1
        selection = self.server._range(LineIndex(text), start, end)
        return self.server.handle({"method": "textDocument/codeAction", "params": {
            "textDocument": self.doc, "range": selection, "context": {"only": [only], "diagnostics": []}}})

    def rewrite(self, source, call, deleted, *, file=None, cursor=False):
        self.open(source, file)
        action, = self.actions(call, cursor=cursor)
        self.assertEqual(action["kind"], "refactor.rewrite")
        self.assertNotIn("isPreferred", action)
        edit, = action["edit"]["changes"][self.doc["uri"]]
        start = source.index(call) + call.index("(") + 1
        self.assertEqual(source[start:start + len(deleted)], deleted)
        self.assertEqual(edit, {"range": self.server._range(LineIndex(source), start, start + len(deleted)),
                                "newText": ""})
        self.assertEqual(self.server.documents[str(self.path)], source)
        self.server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": self.doc, "contentChanges": [{"range": edit["range"], "text": ""}]}})
        changed = source[:start] + source[start + len(deleted):]
        self.assertEqual(self.server.documents[str(self.path)], changed)
        self.assertFalse(any(self.server.published[str(self.path)].values()))
        self.assertEqual(self.actions(call.replace(deleted, "", 1)), [])

    def test_application_fields(self):
        for name, element, size in (("store_cli/input.crk", "u8", "BLOCK"),
                                    ("type_checker/checker/scopes.crk", "ids.FileId", "8")):
            with self.subTest(name=name):
                path = ROOT / "applications" / name
                self.rewrite(path.read_text(), f"buffer.reserve({element}, mut space, {size})",
                             element + ", ", file=path)

    def test_cursor_keeps_comments_mut_and_capacity(self):
        call = "buffer.reserve( Buffer(u8), // allocator\r\n        mut heap, (1 + 3))"
        source = HEADER + f'    print("🌿") let a: Buffer(Buffer(u8)) = try {call} // retain\r\n}}\n'
        self.rewrite(source, call, " Buffer(u8), ", cursor=True)

    def test_refuse_ambiguous_faulty_or_commented_type(self):
        for statement, call in (
            ("let a", "buffer.reserve(u8, mut heap, 4)"),
            ("let a: Buffer(u16)", "buffer.reserve(u8, mut heap, 4)"),
            ("let a: Buffer(u8)", "buffer.reserve(u8, mut heap, bad)"),
            ("let a: Buffer(u8)", "buffer.reserve(// keep\n u8, mut heap, 4)"),
        ):
            with self.subTest(statement=statement, call=call):
                self.open(HEADER + f"    {statement} = try {call}\n}}\n")
                self.assertEqual(self.actions(call), [])

    def test_one_generic_specialization_cannot_justify_a_template_edit(self):
        call = "buffer.reserve(T, mut heap, 4)"
        self.open('import "base:mem"\n'
                  f'fn fresh(comptime T: Type, heap: mut Allocator) -> mem.Error!Buffer(T) {{ return {call} }}\n'
                  'fn run(heap: mut Allocator) -> mem.Error!usize { let a = try fresh(u32, mut heap)\n'
                  '    return a.len }\n')
        self.assertFalse(any(self.server.published[str(self.path)].values()))
        self.assertEqual(self.actions(call), [])

    def test_unsaved_annotation_controls_availability(self):
        call = "buffer.reserve(u8, mut heap, 4)"
        source = HEADER + f"    let a = try {call}\n}}\n"
        self.open(source)
        self.assertEqual(self.actions(call), [])
        for text, count in ((source.replace("let a", "let a: Buffer(u8)"), 1), (source, 0)):
            self.server.handle({"method": "textDocument/didChange", "params": {
                "textDocument": self.doc, "contentChanges": [{"text": text}]}})
            self.assertEqual(len(self.actions(call)), count)
            self.assertEqual(self.server.documents[str(self.path)], text)

    def test_changed_lowered_capacity_rejects_the_edit(self):
        call = "buffer.reserve(u8, mut heap, 4)"
        self.open(HEADER + f"    let a: Buffer(u8) = try {call}\n}}\n")
        original = self.server.analyse_overlay

        def changed(path, overlay):
            checked = original(path, overlay)
            from crank_lang.frontend.error_handlers import nodes_of
            for node in nodes_of(checked._lowered().functions["run"]):
                if node.attrs.get("callee") == "allocator_reserve":
                    node.children[-1].value = 5
            return checked

        with patch.object(self.server, "analyse_overlay", side_effect=changed) as check:
            self.assertEqual(self.actions(call, only="quickfix"), [])
            check.assert_not_called()
            self.assertEqual(self.actions(call), [])
            check.assert_called_once()

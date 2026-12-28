"""An imported scalar rewrite must preserve the declaration and its specialization."""

import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.tooling.lsp_server import LineIndex, Server


# Both providers put keep at the same offset, beyond the edited argument in
# main.crk. Deleting text in main.crk must leave that offset alone.
LIBRARY = "// " + "padding " * 16 + "\npub fn keep(comptime T: Type, x: T) -> T { return x }\n"
NOISY = LIBRARY.replace("return x", "print(x) return x")
SAMPLE = "pub fn sample(x: i32) -> i32 { return keep(i32, x) }\n"
MAIN = ("import library.{keep}\nimport other.{sample}\n"
        "fn run(x: i32) -> i32 { return keep(i32, x) }\n"
        "fn main() { print(sample(2), run(7)) }\n")


class ImportedComptimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.library, self.other = root / "library.crk", root / "other.crk"
        self.main = root / "main.crk"
        self.library.write_text(LIBRARY)
        self.other.write_text(LIBRARY + SAMPLE)
        self.source = MAIN
        self.main.write_text(self.source)
        self.document = {"uri": self.main.as_uri()}

    def open(self):
        server = Server(io.BytesIO())
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**self.document, "text": self.source}}})
        return server

    def actions(self, server):
        analysis = server.analysis(str(self.main))
        self.assertFalse(any(analysis.grouped.values()), analysis.grouped)
        start = self.source.index("keep(i32,")
        return server.code_actions({"textDocument": self.document,
                                    "range": server._range(LineIndex(self.source), start, start),
                                    "context": {"only": ["refactor.rewrite"], "diagnostics": []}})

    def test_only_selected_provider_controls_the_edit(self):
        self.other.write_text(NOISY + SAMPLE)
        server = self.open()
        action, = self.actions(server)
        start = MAIN.index("i32, x")
        self.assertEqual(action["edit"]["changes"], {self.main.as_uri(): [{
            "range": server._range(LineIndex(MAIN), start, start + len("i32, ")), "newText": ""}]})
        self.library.write_text(NOISY)
        self.other.write_text(LIBRARY + SAMPLE)
        self.assertEqual(self.actions(self.open()), [])

    def test_unsaved_provider_overrides_disk_and_close_restores_it(self):
        self.library.write_text(NOISY)
        server = self.open()
        self.assertEqual(self.actions(server), [])
        document = {"uri": self.library.as_uri()}
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**document, "text": LIBRARY}}})
        self.assertTrue(self.actions(server))
        server.handle({"method": "textDocument/didClose", "params": {"textDocument": document}})
        self.assertEqual(self.actions(server), [])

    def test_retarget_without_notification_refuses_stale_provider(self):
        original = self.library.with_name("original.crk")
        alternate = self.library.with_name("alternate.crk")
        self.library.rename(original)
        alternate.write_text(LIBRARY)
        try:
            self.library.symlink_to(original)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlink unavailable: {error}")
        server = self.open()
        self.assertTrue(self.actions(server))
        self.library.unlink()
        self.library.symlink_to(alternate)
        self.assertEqual(self.actions(server), [])
        self.assertTrue(self.actions(self.open()))

    def test_qualified_import_rechecks_pinned_bytes_without_notification(self):
        root = self.main.parent
        (root / "lib").mkdir()
        (root / "crank.toml").write_text('[collections]\nlib = "lib"\n')
        selected = root / "lib" / "values.crk"
        selected.write_bytes(LIBRARY.encode())
        self.source = MAIN.replace("import library.{keep}", 'import "lib:values" as chosen').replace(
            "return keep(", "return chosen.keep(")
        self.main.write_text(self.source)
        self.assertEqual(lock_command(root, out=lambda _: None), 0)
        server = self.open()
        self.assertTrue(self.actions(server))
        # The text seen after newline translation still matches the cached
        # declaration. The bytes checked by the lock have changed.
        selected.write_bytes(LIBRARY.replace("\n", "\r\n").encode())
        self.assertEqual(self.actions(server), [])
        selected.write_bytes(LIBRARY.encode())
        self.assertTrue(self.actions(server))

    def test_same_spelling_signature_and_offset_do_not_prove_identity(self):
        for mismatch in ("declaration", "specialization"):
            with self.subTest(mismatch=mismatch):
                server = self.open()
                self.assertTrue(self.actions(server))
                analyse = server.analyse_overlay

                def redirected(path, overlay, **kwargs):
                    result = analyse(path, overlay, **kwargs)
                    if mismatch == "declaration":
                        uses = result.index.occurrences[path]
                        i = next(i for i, item in enumerate(uses) if item[0] == MAIN.index("keep(i32,"))
                        start, end, hover, (file, first, last) = uses[i]
                        self.assertEqual(file, str(self.library))
                        uses[i] = start, end, hover, (str(self.other), first, last)
                    else:
                        instances = {fn.token.file: fn.attrs for fn in result._lowered().functions.values()
                                     if fn.attrs.get("specialization_identity")}
                        other = instances[str(self.other)]["specialization_identity"]
                        selected = instances[str(self.library)]
                        self.assertNotEqual(selected["specialization_identity"], other)
                        selected["specialization_identity"] = other
                    return result

                with patch.object(server, "analyse_overlay", side_effect=redirected) as checked:
                    self.assertEqual(self.actions(server), [])
                    checked.assert_called_once()

"""Cases where a checked generic call should keep its explicit arguments."""

import io
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from crank_lang.tooling.lsp_server import LineIndex, Server


KEEP = "fn keep(comptime T: Type, x: T) -> T { return x }\n"
RUN = "fn run(x: i32) -> i32 { return keep(i32, x) }\n"
MAIN = "fn main() { print(run(7)) }\n"


class ComptimeRefusalTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name).resolve() / "main.crk"
        self.file.touch()

    def open_call(self, source, needle="keep(i32,"):
        server = Server(io.BytesIO())
        document = {"uri": self.file.as_uri()}
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {**document, "text": source}}})
        # A broken original would make every refusal pass trivially.
        errors = server.analysis(str(self.file)).grouped
        self.assertFalse(any(errors.values()), errors)
        start = source.index(needle) + needle.index("(") + 1
        selection = server._range(LineIndex(source), start, start)
        return server, {"textDocument": document, "range": selection,
                        "context": {"only": ["refactor.rewrite"], "diagnostics": []}}

    def refused(self, source, needle="keep(i32,"):
        server, params = self.open_call(source, needle)
        self.assertEqual(server.code_actions(params), [])
        self.assertEqual(server.documents[str(self.file)], source)

    def test_inference_needs_more_than_named_runtime_inputs(self):
        self.refused(KEEP + RUN.replace("i32, x", "i32, 7") + MAIN)
        # Only the result annotation can select the concrete specialization.
        conversion = "fn convert(comptime T: Type, x: i32) -> T { return x as T }\n"
        self.refused(conversion + "fn run(x: i32) -> u8 { return convert(u8, x) }\n" + MAIN, "convert(u8,")
        # No expected result, so omitting the type here would be E360.
        self.refused(conversion + "fn main() { let x: i32 = 7 print(convert(u8, x)) }\n", "convert(u8,")

    def test_slice_borrows_and_explicit_modes(self):
        self.refused("fn first(comptime T: Type, xs: []T) -> T { return xs[0] }\n"
                     "fn main() { let xs = [2]i32 { 3, 5 } print(first(i32, xs)) }\n", "first(i32,")
        self.refused("fn tail(comptime T: Type, xs: []T) -> []T { return xs[1..] }\n"
                     "fn main() { let xs = [2]i32 { 3, 5 } let s = view(xs) print(tail(i32, s)[0]) }\n",
                     "tail(i32,")
        self.refused("fn replace(comptime T: Type, x: mut T, y: T) { x = y }\n"
                     "fn main() { mut x = 1 let y = 2 replace(i32, mut x, y) print(x) }\n", "replace(i32,")
        self.refused("fn inspect(comptime T: Type, x: ref T) -> T { return x }\n"
                     "fn main() { let x = 1 print(inspect(i32, ref x)) }\n", "inspect(i32,")

    def test_effects_in_local_and_imported_declarations(self):
        self.refused(KEEP.replace("return x", "print(x) return x") + RUN + MAIN)
        self.refused("fn log_call() { print(1) }\n" + KEEP.replace("return x", "log_call() return x") + RUN + MAIN)
        self.file.with_name("library.crk").write_text("pub " + KEEP.replace("return x", "print(x) return x"))
        self.refused("import library.{keep}\n" + RUN + MAIN)

    def test_comments_and_multiline_arguments(self):
        for gap in (" // document the specialization\n", "\n"):
            with self.subTest(gap=gap):
                self.refused(KEEP + RUN.replace("i32, x", "i32," + gap + "    x") + MAIN)

    def test_matching_name_and_operands_cannot_replace_specialization_identity(self):
        server, params = self.open_call(KEEP + RUN + MAIN)
        analyse = server.analyse_overlay

        def changed_instance(*args, **kwargs):
            result = analyse(*args, **kwargs)
            # Simulate a checker regression that reuses the numbered instance
            # name for a different specialization with the same signature.
            functions = result._lowered().functions.values()
            instance, = [f for f in functions if f.attrs.get("specialization_identity")]
            instance.attrs["specialization_identity"] = ("different",)
            return result

        with patch.object(server, "analyse_overlay", side_effect=changed_instance) as checked:
            self.assertEqual(server.code_actions(params), [])
            checked.assert_called_once()

    def test_changed_import_between_checks(self):
        library = self.file.with_name("library.crk")
        library.write_text("pub fn input_number() -> i32 { return 7 }\n")
        source = "import library.{input_number}\n" + KEEP + RUN + MAIN.replace("run(7)", "run(input_number())")
        server, params = self.open_call(source)
        self.assertTrue(server.code_actions(params))
        library.write_text("pub fn input_number() -> i32 { return 8 }\n")
        self.assertEqual(server.code_actions(params), [])

    def test_previous_success_does_not_mask_current_errors(self):
        source = KEEP + RUN + MAIN
        server, params = self.open_call(source)
        invalid = source.replace("run(7)", "run(unknown)")
        server.handle({"method": "textDocument/didChange", "params": {
            "textDocument": params["textDocument"], "contentChanges": [{"text": invalid}]}})
        self.assertTrue(any(server.analysis(str(self.file)).grouped.values()))
        self.assertEqual(server.code_actions(params), [])

    def test_same_cursor_with_stale_analysis(self):
        source = KEEP + RUN + MAIN
        server, params = self.open_call(source)
        self.assertEqual([a["title"] for a in server.code_actions(params)], ["Omit inferred comptime arguments"])
        # Both texts check, and the same range still lands on a type argument.
        server.documents[str(self.file)] = source.replace("i32", "i64")
        self.assertEqual(server.code_actions(params), [])

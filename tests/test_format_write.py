"""format.write: the calls it becomes, the places of its errors, and what a program without it pays."""
import io
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.frontend.format_calls import FUNCTION, pieces  # noqa: E402
from crank_lang.frontend.frontend import Fault, compile_source, lex  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.tooling.lsp_server import Server  # noqa: E402

HEAD = '''import "base:mem"
import "core:format"
import "core:text" as texts
error Failure { include format.AppendError }
type Point { x: i32, y: i32 }
impl format.Describe for Point from fields
'''
BY_HAND = HEAD + '''
fn show(out: mut Buffer(u8), at: usize, size: i16, wide: u64, name: str, title: ref texts.Text, raw: []u8, point: ref Point) -> Failure!void {
    try buffer.append(mut out, "a ")
    try format.append_u64(mut out, at as u64)
    try buffer.push(mut out, 32)
    try format.append_u64(mut out, wide)
    try buffer.append(mut out, view(name))
    try buffer.append(mut out, texts.as_bytes(title))
    try buffer.append(mut out, raw)
    try format.append(mut out, point)
    try buffer.push(mut out, 10)
}
fn lines(out: mut format.Writer, at: usize, size: i16, wide: u64, name: str, title: ref texts.Text, raw: []u8, point: ref Point) -> Failure!void {
    try format.text(mut out, "a ")
    try format.decimal_u64(mut out, at as u64)
    try format.byte(mut out, 32)
    try format.decimal_i64(mut out, size as i64)
    try format.decimal_u64(mut out, wide)
    try format.text(mut out, name)
    try format.owned_text(mut out, title)
    try format.bytes(mut out, raw)
    try format.boolean(mut out, wide > 1)
    try format.Describe.describe(point, mut out)
    try format.byte(mut out, 10)
}
fn main() {}
'''
IN_ONE_CALL = HEAD + '''
fn show(out: mut Buffer(u8), at: usize, size: i16, wide: u64, name: str, title: ref texts.Text, raw: []u8, point: ref Point) -> Failure!void {
    try format.write(mut out, "a {} {}{}{}{}{}\\n", at, wide, name, title, raw, point)
}
fn lines(out: mut format.Writer, at: usize, size: i16, wide: u64, name: str, title: ref texts.Text, raw: []u8, point: ref Point) -> Failure!void {
    try format.write(mut out, "a {} {}{}{}{}{}{}{}\\n", at, size, wide, name, title, raw, wide > 1, point)
}
fn main() {}
'''


def checked(source):
    _, _, checker, diagnostics = compile_source(source)
    return checker, diagnostics


def literal(text): return next(token for token in lex(text)[0] if token.kind == "string")


class ExpansionTests(unittest.TestCase):
    def emitted(self, source):
        checker, diagnostics = checked(source)
        self.assertEqual([], [d.message for d in diagnostics])
        return CBackend(lower(checker)).generate()[0]

    def test_a_tried_call_is_the_chain_that_a_person_writes(self):
        self.assertEqual(self.emitted(BY_HAND), self.emitted(IN_ONE_CALL))

    def test_another_call_has_a_function_that_c_expands(self):
        checker, diagnostics = checked(HEAD + '''
fn show(out: mut Buffer(u8), at: usize) -> mem.Error!void { return format.write(mut out, "{};", at) }
fn main() {}
''')
        self.assertEqual([], diagnostics)
        ir = lower(checker)
        made = [name for name in ir.functions if name.startswith(FUNCTION)]
        self.assertEqual([FUNCTION + "1__show"], made)
        self.assertTrue(ir.functions[made[0]].attrs["written_in_place"])

    def test_a_program_without_the_call_reads_no_more(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            for call, read in (("format.text(mut out, name)", False), ('format . write(mut out, "{}", name)', True)):
                path.write_text(HEAD + f"fn show(out: mut format.Writer, name: str) -> format.Error!void {{ try {call} }}\nfn main() {{}}\n", encoding="utf-8")
                _, _, diagnostics, sources = compile_path(path)
                self.assertEqual([], diagnostics)
                self.assertEqual(read, any(Path(name).name == "format_write.crk" for name in sources))


class PlaceTests(unittest.TestCase):
    def test_the_texts_between_placeholders(self):
        for source, texts, holes in (
                ('""', [""], 0), ('"a"', ["a"], 0), ('"{}"', ["", ""], 1), ('"a{}{}b"', ["a", "", "b"], 2), ('"{{}}"', ["{}"], 0),
                ('"{{{}}}"', ["{", "}"], 1), (r'"\"{}\\"', ['"', "\\"], 1), (r'"\xc3\xa9{}\u00e9\0"', ["é", "é\0"], 1),
                (r'"\x7b\u007d"', ["", ""], 1), ('"é{}"', ["é", ""], 1), (r'"\ud83d\ude00{}"', ["\U0001f600", ""], 1)):
            with self.subTest(source=source):
                found, places = pieces(literal(source))
                self.assertEqual((texts, holes), (found, len(places)))

    def test_what_is_no_format(self):
        for source, wrong in (('"a{"', "{"), ('"a}"', "}"), ('"a{ }"', "{ }"), ('"é{0} {}"', "{0}"), ('"{a{}"', "{a{}"), ('"{}}"', "}"),
                              (r'"\t{:>8}"', "{:>8}"), (r'"\n{?}"', "{?}")):
            with self.subTest(source=source):
                token = literal("  " + source)
                with self.assertRaises(Fault) as refused: pieces(token)
                place = refused.exception.diagnostic.token
                self.assertEqual("E342", refused.exception.diagnostic.code)
                self.assertEqual(wrong, place.text)
                self.assertEqual(wrong, ("  " + source)[place.start:place.end])
                self.assertEqual(place.start + 1, place.col)

    def test_errors_point_into_the_format_or_at_the_value(self):
        for call, code, shown in (
                ('"a {} b {}\\n", at', "E341", "{}\\n"), ('"a {}", at, at + 1', "E341", "+ 1"), ('"\\t{x}", at', "E342", "{x}"),
                ('"{} {}", at, none', "E343", "none"), ("name", "E340", "name")):
            with self.subTest(call=call):
                source = HEAD + ('type None { x: u8 }\nfn show(out: mut Buffer(u8), at: u32, name: str, none: None) -> Failure!void { try format.write(mut out, '
                                 + call + ") }\nfn main() {}\n")
                _, diagnostics = checked(source)
                self.assertEqual([code], [d.code for d in diagnostics])
                self.assertTrue(source[diagnostics[0].token.start:].startswith(shown), source[diagnostics[0].token.start:][:20])


class EditorTests(unittest.TestCase):
    def test_each_name_is_found_once(self):
        text = HEAD + """fn show(out: mut Buffer(u8), more: u32) -> mem.Error!void {
    try format.write(mut out, "{}", more)
    return format.write(mut out, "{}", more)
}
fn main() {}
"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "main.crk"
            path.write_text(text, encoding="utf-8")
            server, document = Server(io.BytesIO()), {"uri": path.as_uri()}
            server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {**document, "text": text}}})
            lines = text.split("\n")
            first = next(number for number, line in enumerate(lines) if "try format.write" in line)

            def ask(method, name):
                place = {"line": first, "character": lines[first].index(name)}
                return server.handle({"method": "textDocument/" + method, "params": {
                    "textDocument": document, "position": place, "context": {"includeDeclaration": True}}})

            self.assertEqual([first - 1, first, first + 1], sorted(found["range"]["start"]["line"] for found in ask("references", "more")))
            self.assertIn("more: u32", ask("hover", "more")["contents"]["value"])
            found, = ask("definition", "write")
            self.assertEqual("format.crk", Path(found["uri"]).name)
            self.assertIn("fn write", ask("hover", "write")["contents"]["value"])


class BackendTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_the_backends_agree(self):
        from tools.checks import fuzz_differential as fuzz
        source = HEAD + '''
fn end(out: mut Buffer(u8), value: f64) -> mem.Error!void { return format.write(mut out, "{}\\n", value > 0.0) }
fn all(out: mut Buffer(u8), value: f64) -> Failure!void {
    try format.write(mut out, "{} {} {}|", value, value as f32, Point { x: 1, y: -1 })
    try end(mut out, value)
}
fn main() -> Failure!void {
    mut heap = system_allocator()
    mut line = try buffer.reserve(u8, mut heap, 0)
    for value in [4]f64 { 0.1, -2.5e-7, 3.0, 1e22 } { try all(mut line, value) }
    print(line)
}
'''
        with tempfile.TemporaryDirectory() as folder: results = fuzz.execute(source, folder)
        self.assertEqual({"interpreter", "native", "clang-wasm", "direct-wasm"}, set(results))
        self.assertFalse(fuzz.divergence(results), results)
        shown = bytes(int(part) for part in results["interpreter"]["output"].decode().strip()[1:-1].split(","))
        self.assertEqual(b"0.1 0.1 Point { x: 1, y: -1 }|true\n-2.5e-07 -2.5e-07 Point { x: 1, y: -1 }|false\n"
                         b"3.0 3.0 Point { x: 1, y: -1 }|true\n1e+22 1e+22 Point { x: 1, y: -1 }|true\n", shown)


if __name__ == "__main__": unittest.main()

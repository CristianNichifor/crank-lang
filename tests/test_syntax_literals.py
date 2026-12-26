"""Short literal forms are spellings: they mean, and compile to, the long form."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault, Parser, byte_literal, compile_source, lex
from crank_lang.tooling.source_formatter import format_source

ROOT = Path(__file__).resolve().parent.parent
TOOLS = shutil.which("clang") and shutil.which("node")


def crank(*args):
    return subprocess.run([sys.executable, "crank", *map(str, args)], capture_output=True, text=True, timeout=120, cwd=ROOT)


def codes(source):
    return [d.code for d in compile_source(source)[3]]


class SameCode(unittest.TestCase):
    """Compares what two spellings of one program emit."""

    def emitted(self, path, source):
        """The C text and the Direct Wasm module of source, compiled as path."""
        path.write_text(source)
        for backend in ("clang", "direct"):
            built = crank("build", "--target", "wasm", "--wasm-backend", backend, "-o", path.parent / backend, path)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        return (path.parent / "clang/module.c").read_text(), (path.parent / "direct/module.wasm").read_bytes()

    def assert_same_code(self, short, long):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "same.crk"
            for one, other in zip(self.emitted(path, short), self.emitted(path, long)): self.assertTrue(one == other)

    def assert_four_backends(self, path, tests):
        ran = crank("test", "--backend", "all", path)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count(f"{tests}/{tests} tests passed"), 4, ran.stdout)
        self.assertNotIn("SKIP", ran.stdout)


class ByteLiteralTests(SameCode):
    def test_every_printable_character_and_escape(self):
        for value in range(32, 127):
            if chr(value) in "'\\": continue
            tokens, diagnostics = lex(f"'{chr(value)}'")
            self.assertEqual(diagnostics, [])
            self.assertEqual([t.kind for t in tokens], ["number", "eof"])
            self.assertEqual(byte_literal(tokens[0].text), value)
        for text, value in (("\\n", 10), ("\\r", 13), ("\\t", 9), ("\\0", 0), ("\\\\", 92), ("\\'", 39),
                            *((f"\\x{value:02x}", value) for value in range(256)), ("\\xfF", 255)):
            self.assertEqual(lex(f"'{text}'")[1], [])
            self.assertEqual(byte_literal(f"'{text}'"), value)

    def test_one_diagnostic_for_a_malformed_literal(self):
        for text in ("'é'", "'ab'", "''", "'\\x4'", "'\\x4g'", "'\\x414'", "'\\X41'", "'\t'"):
            diagnostics = lex(f"let x = {text}")[1]
            self.assertEqual([d.code for d in diagnostics], ["E001"], text)
            self.assertIn("string in double quotes", diagnostics[0].hint)

    def test_formatter_keeps_literals_that_look_like_syntax(self):
        source = "fn main() {\n    let open = '{'\n    let close = '}'\n    print(open - ',', close, '\"', -1)\n}\n"
        self.assertEqual(format_source(source), source)
        self.assertEqual(format_source("fn main() { print('a'+'\\'') }"), "fn main() { print('a' + '\\'') }\n")

    def test_type_comes_from_context(self):
        for body in ("let a: i64 = 'a'", "let a: u32 = 1 let b = a + 'a'", "let a: u8 = 'a' + 1", "let a: u8 = 1 + 'a'",
                     "let a = 'a' let b: u8 = a", "let a: u8 = 1 print('0' + a)"):
            self.assertEqual(codes(f"fn main() {{ {body} }}"), [], body)
        for body in ("let a = 'a' let b: i32 = a", "let a: bool = 'a'", "let a: u8 = 'z' * 3"):
            self.assertNotEqual(codes(f"fn main() {{ {body} }}"), [], body)

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_same_code_as_the_number(self):
        # 048 is the number 48 in as many columns as '0'.
        source = ("fn digit(byte: u8) -> i32 {\n"
                  "    if byte < '0' or byte > '9' { return 0 }\n"
                  "    match byte { '0'..='4' { return 1 } _ {} }\n"
                  "    return (byte - '0') as i32\n}\n"
                  "fn main() { print(digit('7')) let wide: u64 = 'a' print(wide) }\n")
        long = source.replace("'0'", "048").replace("'9'", "057").replace("'4'", "052").replace("'7'", "055").replace("'a'", "097")
        self.assert_same_code(source, long)

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_fixture_on_four_backends(self):
        self.assert_four_backends(ROOT / "tests/pass/byte-literals.crk", 2)


class NumberPrefixTests(SameCode):
    def test_value_is_that_of_the_decimal_number(self):
        for text, value in (("0x0", 0), ("0xff", 255), ("0xFf", 255), ("0x1e5", 485), ("0x00ff", 255), ("0b0", 0), ("0b1010", 10)):
            tokens, diagnostics = lex(text)
            self.assertEqual((diagnostics, [t.text for t in tokens]), ([], [text, "<eof>"]))
            node = Parser(text).expr()
            self.assertEqual((type(node.value), node.value, node.attrs), (int, value, {}), text)

    def test_one_diagnostic_for_a_malformed_number(self):
        for text in ("0x", "0b", "0xg", "0x1g", "0b2", "0b12", "0X1f", "0B1", "0x1_f", "0b1_0", "0xé"):
            for body in (f"let x = {text}", f"match 1 {{ {text} {{}} _ {{}} }}"):
                diagnostics = compile_source(f"fn main() {{\n    {body}\n}}")[3]
                self.assertEqual(diagnostics[0].code, "E001", text)
                self.assertIn("without separators", diagnostics[0].hint)

    def test_formatter_keeps_the_spelling(self):
        self.assertEqual(format_source("fn main() { print(0xFf&0b01,-0x1) }"), "fn main() { print(0xFf & 0b01, -0x1) }\n")

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_same_code_as_the_decimal_number(self):
        # Leading zeros keep the columns.
        source = ("fn low(byte: u8) -> i32 {\n    match byte { 0x10..=0x1f { return 0b11 } _ {} }\n"
                  "    return (byte & 0x7f) as i32\n}\nfn main() { print(low(0xff)) }\n")
        long = source
        for short, number in (("0x10", "0016"), ("0x1f", "0031"), ("0b11", "0003"), ("0x7f", "0127"), ("0xff", "0255")):
            long = long.replace(short, number)
        self.assert_same_code(source, long)

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_fixture_on_four_backends(self):
        self.assert_four_backends(ROOT / "tests/pass/number-prefixes.crk", 3)


class BitOperatorPrecedenceTests(unittest.TestCase):
    def shape(self, text):
        def walk(n): return f"({walk(n.children[0])}{n.value}{walk(n.children[1])})" if n.kind == "binary" else str(n.value)
        return walk(Parser(text).expr())

    def test_bit_operators_bind_tighter_than_comparisons(self):
        for compare in ("==", "!=", "<", "<=", ">", ">="):
            for bit in ("&", "^", "|"):
                self.assertEqual(self.shape(f"a {bit} b {compare} c"), f"((a{bit}b){compare}c)")
                self.assertEqual(self.shape(f"a {compare} b {bit} c"), f"(a{compare}(b{bit}c))")

    def test_the_other_levels_keep_their_order(self):
        self.assertEqual(self.shape("a | b ^ c & d << e + f * g"), "(a|(b^(c&(d<<(e+(f*g))))))")
        self.assertEqual(self.shape("a or b and c == d < e | f"), "(aor(band(c==(d<(e|f)))))")

    def test_a_comparison_is_no_operand_of_a_bit_operator(self):
        # So no program that compiled before the levels changed means something else now.
        for body in ("(a == 1) & (b == 2)", "a & (b != 0)", "(a < b) | a", "true ^ false"):
            self.assertEqual(codes(f"fn main() {{ let a = 1 let b = 2 print(a, b, {body}) }}"), ["E103"], body)


class ErrorTextViewTests(SameCode):
    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_fixture_on_four_backends(self):
        self.assert_four_backends(ROOT / "tests/pass/error-text-view.crk", 1)


class ByteEscapeTests(SameCode):
    def text(self, literal):
        try: return Parser(literal).expr().value
        except Fault as fault: return fault.diagnostic.code

    def test_bytes_of_a_string(self):
        for literal, text in ((r'"\x41"', "A"), (r'"\x00\x7f"', "\0\x7f"), (r'"a\xc3\xA9b"', "aéb"), (r'"\xf0\x9f\x99\x82"', "🙂"),
                              (r'"\\x41"', r"\x41"), (r'"\0é"', "\0é"), (r'"a\01\\0\x00"', "a\x001\\0\0"), (r'"\\\x41\n\""', '\\A\n"'), (r'"\u00e9\x21"', "é!"),
                              (r'"\ud83d\ude42\x21"', "🙂!")):
            self.assertEqual(self.text(literal), text, literal)

    def test_a_string_stays_valid_utf8(self):
        for literal in (r'"\xff"', r'"\xc3"', r'"\xc3("', r'"\x80"', r'"\xc0\x80"', r'"\xed\xa0\x80"', r'"\xf4\x90\x80\x80"', r'"\xe9é"',
                        r'"\x4"', r'"\xg1"', r'"\x"', r'"\X41"', r'"\q\x41"', r'"\ud83d\x41"'):
            self.assertEqual(self.text(literal), "E001", literal)
        diagnostics = compile_source(r'fn main() { print("ok \xff") }')[3]
        self.assertIn(r"byte 3 is \xff", diagnostics[0].message)

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_same_code_as_the_characters(self):
        short = "fn main() {\n    let mark: u8 = '\\x1b'\n    print(mark, \"\\x1b[1m\\xc3\\xa9\")\n}\n"
        self.assert_same_code(short, short.replace("'\\x1b'", "000027").replace("\\x1b", "\\u001b").replace("\\xc3\\xa9", "é"))

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_fixture_on_four_backends(self):
        self.assert_four_backends(ROOT / "tests/pass/byte-escapes.crk", 4)


class OpenConstructorTests(SameCode):
    SHORT = ("error Error { Negative = \"negative\" }\n\nenum Maybe(comptime T: Type) { None, Some(T) }\n"
             "type Box(comptime T: Type) { value: T, spare: Maybe(T) }\n"
             "fn find(wanted: i32) -> Error!Maybe(i32) {\n"
             "    if wanted < 0 { fail Error.Negative }\n"
             "    if wanted == 0 { return Maybe.None }\n"
             "    return Maybe.Some(wanted)\n}\n"
             "fn boxed(comptime T: Type, value: T) -> Box(T) { return Box { value, spare: Maybe.None } }\n"
             "fn main() {\n"
             "    let found = find(3) catch Maybe.None\n"
             "    assert_equal(found, Maybe.Some(3))\n"
             "    print(found, boxed(i32, 7))\n}\n")

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_same_code_as_written_arguments(self):
        head, body = self.SHORT.split("fn find")
        long = "fn find" + re.sub(r"Maybe\.(?=None|Some)", "Maybe(i32).", body)
        long = long.replace("return Box { value, spare: Maybe(i32).None", "return Box(T) { value, spare: Maybe(T).None")
        self.assertEqual(long.count("(i32)."), 4)
        self.assert_same_code(self.SHORT, head + long)

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_fixture_on_four_backends(self):
        self.assert_four_backends(ROOT / "tests/pass/open-constructors.crk", 5)

    def test_only_the_place_decides(self):
        head = self.SHORT.split("fn find")[0] + "fn take(value: Maybe(u8)) {}\n"
        for body in ("take(Maybe.Some(1))", "mut a: Maybe(u8) = Maybe.None a = Maybe.Some(2) take(a)",
                     "let f: fn(i32) -> i32 = id"):
            extra = "fn id(x: i32) -> i32 { return x }\n"
            self.assertEqual(codes(head + extra + f"fn main() {{ {body} }}"), [], body)
        for body, code in (("let a = Maybe.None", "E130"), ("print(Maybe.Some(1))", "E130"), ("Maybe.Some(1)", "E130"),
                           ("let a: i32 = Maybe.Some(1)", "E103"), ("take(Maybe.Some(true))", "E103"),
                           ("take(Maybe.Other)", "E190"), ("let a = Box { value: 1, spare: Maybe.None }", "E130")):
            self.assertEqual(codes(head + f"fn main() {{ {body} }}"), [code], body)


class StringBytesTests(SameCode):
    SHORT = ("enum Level { Info, Warn }\n"
             "fn count(data: []u8) -> usize { return data.len }\n"
             "fn name(level: Level) -> []u8 {\n"
             "    match level { Level.Info { return \"info\" } Level.Warn { return \"warn\" } }\n}\n"
             "type Line { text: []u8, number: i32 }\n"
             "fn first() -> Line { return Line { text: \"field\", number: 1 } }\n"
             "fn quiet(word: []u8) -> bool { return word == \"DEBUG\" or \"TRACE\" == word or word != \"\" }\n"
             "fn main() {\n"
             "    print(count(\"three\"))\n"
             "    print(quiet(name(Level.Warn)), first().text.len)\n"
             "    let line: []u8 = \"bound\"\n"
             "    assert_equal(line, \"bound\")\n}\n")

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_same_code_as_view(self):
        long = re.sub(r'("\w*")', r"view(\1)", self.SHORT)
        self.assertEqual(long.count("view("), 9)
        self.assert_same_code(self.SHORT, long)

    @unittest.skipUnless(TOOLS, "needs clang and node")
    def test_fixture_on_four_backends(self):
        self.assert_four_backends(ROOT / "tests/pass/string-literal-bytes.crk", 3)
        self.assert_four_backends(ROOT / "tests/pass/string-literal-field.crk", 3)

    def test_a_str_variable_names_the_conversion(self):
        diagnostics = compile_source((ROOT / "tests/reject/string-literal-bytes-variable.crk").read_text())[3]
        self.assertEqual([(d.code, d.hint) for d in diagnostics], [("E103", "Write view(text) to read the bytes of a str.")])

    def test_no_mutable_route_to_the_bytes(self):
        declarations = ("type Writer { data: mut []u8 }\ntype Reader { data: []u8 }\n"
                        "fn clear(data: mut []u8) { for mut b in data { b = 0 } }\n"
                        "fn greeting() -> []u8 { return \"abc\" }\nfn same(data: []u8) -> []u8 { return data }\n")
        line = 'let line: []u8 = "abc" '
        routes = {
            line + "line[0] = 'x'": "E110", line + "line[0] += 1": "E110", line + "line[0..2][0] = 'x'": "E110",
            line + "let part = line[0..2] part[0] = 'x'": "E110", "mut line: []u8 = \"abc\" line[0] = 'x'": "E110",
            "mut line = greeting() line[0] = 'x'": "E110", "greeting()[0] = 'x'": "E110",
            "let w: mut []u8 = \"abc\" w[0] = 'x'": "E002",
            'clear("abc")': "E111", 'clear(mut "abc")': "E110", line + "clear(mut line)": "E110",
            line + "clear(mut line[0..2])": "E110", "clear(mut greeting())": "E110", line + "clear(mut same(line))": "E110",
            "let w = Writer { data: \"abc\" } w.data[0] = 'x'": "E714", line + "let w = Writer { data: line } w.data[0] = 'x'": "E714",
            line + "mut w = Writer { data: line[0..2] } w.data[0] = 'x'": "E714",
            line + "mut r = Reader { data: line } r.data[0] = 'x'": "E245", line + "mut r = Reader { data: line } clear(mut r.data)": "E245",
            line + "mut r = Reader { data: line } clear(mut r.data[0..2])": "E245",
            line + "mut r = Reader { data: line } for mut b in r.data { b = 0 }": "E245",
            "mut r = Reader { data: \"abc\" } r.data[0] = 'x'": "E245", "mut r = Reader { data: \"abc\" } clear(mut r.data)": "E245",
            "mut r = Reader { data: \"abc\" } for mut b in r.data { b = 0 }": "E245",
            line + "for mut b in line { b = 0 }": "E110", line + "for mut b in line[0..2] { b = 0 }": "E110",
            'for mut b in view("abc") { b = 0 }': "E122", "for mut b in greeting() { b = 0 }": "E122",
            line + "let p = mut line[0] p = 'x'": "E110", line + "let Reader {data} = Reader { data: line } clear(mut data)": "E110",
        }
        for body, code in routes.items():
            with self.subTest(body): self.assertEqual(codes(f"{declarations}fn main() {{ {body} }}")[:1], [code])
        for value in ('"abc"', "line", "line[0..2]", "greeting()", "same(line)", 'same("abc")'):
            with self.subTest(value):
                source = f"{declarations}fn point(data: mut []u8) {{ {line} data = {value} data[0] = 'x' }}\nfn main() {{}}\n"
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "main.crk"
                    path.write_text(source)
                    with self.assertRaises(Fault) as raised: checked(path)
                self.assertEqual(raised.exception.diagnostic.code, "E171")
                self.assertIn("they are read-only", raised.exception.diagnostic.message)

    def test_only_a_literal_in_a_bytes_position(self):
        for body in ('let a = "x" let b: str = a', 'print("x" == "y")', 'let a: []u8 = "x" let b = a[0..1] print(b.len)',
                     'let a: []u8 = ("x") print(a == ("x"))'):
            self.assertEqual(codes(f"fn main() {{ {body} }}"), [], body)
        for body in ('let s = "x" let a: []u8 = s', 'let a: []u8 = "x" let s = "x" print(a == s)', 'let a: [1]u8 = "x"',
                     'let a = [1]i32 {1} print(a == "x")', 'let a: i32 = 1 print(a == "x")'):
            self.assertEqual(codes(f"fn main() {{ {body} }}")[:1], ["E103"], body)


if __name__ == "__main__":
    unittest.main()

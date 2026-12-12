"""Short literal forms are spellings: they mean, and compile to, the long form."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from frontend import byte_literal, compile_source, lex
from source_formatter import format_source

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
        for text, value in (("\\n", 10), ("\\r", 13), ("\\t", 9), ("\\0", 0), ("\\\\", 92), ("\\'", 39)):
            self.assertEqual(lex(f"'{text}'")[1], [])
            self.assertEqual(byte_literal(f"'{text}'"), value)

    def test_one_diagnostic_for_a_malformed_literal(self):
        for text in ("'é'", "'ab'", "''", "'\\x41'", "'\t'"):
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


if __name__ == "__main__":
    unittest.main()

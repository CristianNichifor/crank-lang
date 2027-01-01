"""Differential checks for the bounded Crank lexer slice."""
from pathlib import Path
import subprocess
import sys
import unittest

from crank_lang.frontend.frontend import lex


ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "selfhost" / "driver.crk"
KINDS = ["space", "comment", "nl", "number", "string", "id", "op", "bad", "eof"]
VECTORS = [
    "",
    "let name_2 = 12 0.5 12. 3e4 2.0E-3\n",
    '"plain" "escaped \\\" quote" "slash \\\\"\n',
    "0x2a+0b101 0xff..0xFE 0b0.5 00x1 0XFF 0B11\r\n",
    "0x 0b 0b12 0X_bad 0xg2Z 0b_01 0x1e+2 0B",
    r"'a' ' ' '~' '\n' '\r' '\t' '\0' '\\' '\'' '\x00' '\xFf'",
    r"'' 'ab' '\q' '\x' '\xf' '\xFF0' '\xzg' '\X00' 'a\'b'",
    "'\t' '\r' '\x00' '\x7f' '\"' '//' // 'a'\r\n'b'",
    "'unfinished\\\nnext 'closed' 'a''b' '",
    "'trailing\\",
    "// comment\r\nfoo\tbar\r baz\n",
    "-> == != <= >= += -= *= /= << >> .. { } ( ) [ ] , : ; . + = * / % < > ! & | ^ -\n",
    '"unterminated',
    '"unfinished\\\nnext "closed"\n',
    "@\\? 1e+ 4.2e-\n",
    "_a9\r\n//x\n",
    "".join("'" + prefix + chr(byte) + "'\n" for prefix in ("", "\\") for byte in range(128)),
    "".join(chr(byte) + " " for byte in range(128)),
]


class SelfhostLexerTests(unittest.TestCase):
    def test_interpreter_matches_frontend_on_ascii_vectors(self):
        for source in VECTORS:
            with self.subTest(source=source):
                expected, diagnostics = lex(source)
                self.assertTrue(all(token.kind != "bad" or token.text for token in expected))
                self.assertTrue(all(d.code == "E001" for d in diagnostics))
                run = subprocess.run(
                    [sys.executable, str(ROOT / "crank"), "run", str(DRIVER)],
                    input=source.encode("ascii"), capture_output=True, cwd=ROOT, timeout=10,
                )
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                actual = [tuple(map(int, row.split())) for row in run.stdout.decode().splitlines()]
                self.assertEqual(len(actual), len(expected), run.stdout.decode())
                for row, token in zip(actual, expected):
                    code, start, end, line, col = row
                    self.assertEqual(KINDS[code], token.kind)
                    self.assertEqual((start, end, line, col),
                                     (token.start, token.end, token.line, token.col))
                    spelling = "<eof>" if token.kind == "eof" else source[start:end]
                    self.assertEqual(spelling, token.text)

    def test_utf8_byte_ranges_and_scalar_columns(self):
        for source in (
            "٣ 1٣ 1.५ 1e１ 1e+２ 𝟜𝟝 3.2\r\nα🙂x",
            'fn café(){ "税" ٣ }', '"unclosed é', "unclosed 'é",
            "x // é–💡\r\n/// e\u0301\nnext // 終", '"unfinished // €\nfoo',
            r'"hé\u0000🙂" == "hé" // 😀', '"// é" x "\\\\💡" "e\u0301" tail',
            r'"escaped \"💡" "\é" "😄"x', "'é' '💡' 'a' '\\é' next",
        ):
            with self.subTest(source=source):
                expected, _ = lex(source)
                data = source.encode()
                run = subprocess.run(
                    [sys.executable, str(ROOT / "crank"), "run", str(DRIVER)],
                    input=data, capture_output=True, cwd=ROOT, timeout=10,
                )
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                actual = [tuple(map(int, row.split())) for row in run.stdout.splitlines()]
                self.assertEqual(len(actual), len(expected))
                for (kind, start, end, line, col), token in zip(actual, expected):
                    self.assertEqual((KINDS[kind], line, col), (token.kind, token.line, token.col))
                    self.assertEqual(start, len(source[:token.start].encode()))
                    self.assertEqual(end, len(source[:token.end].encode()))
                    if token.kind != "eof":
                        self.assertEqual(data[start:end].decode(), token.text)

    def test_invalid_utf8_in_code_comments_and_literals(self):
        for source in (b"name \xc3", b'"// \xc3"', b"//\x80",
                       b"//\xc0\xaf", b"//\xed\xa0\x80", b"//\xf4\x90\x80\x80",
                       b"//\xe2\x82\n", b"//\xe2\x82", b'"\xf4\x90\x80\x80"',
                       b'"escape \\\xc3"', b"'\xed\xa0\x80'", b'"\xc3\xa9"\xc3'):
            with self.subTest(source=source):
                run = subprocess.run(
                    [sys.executable, str(ROOT / "crank"), "run", str(DRIVER)],
                    input=source, capture_output=True, cwd=ROOT, timeout=10,
                )
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(b"valid UTF-8", run.stdout)

    def test_source_limit_is_enforced(self):
        run = subprocess.run(
            [sys.executable, str(ROOT / "crank"), "run", str(DRIVER)],
            input=b"x" * (1024 * 1024 + 1), capture_output=True, cwd=ROOT, timeout=10,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(b"source exceeds 1 MiB", run.stdout)


if __name__ == "__main__":
    unittest.main()

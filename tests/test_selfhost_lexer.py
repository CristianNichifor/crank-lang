"""Differential checks for the bounded ASCII Crank lexer slice."""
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
    "// comment\r\nfoo\tbar\r baz\n",
    "-> == != <= >= += -= *= /= << >> .. { } ( ) [ ] , : ; . + = * / % < > ! & | ^ -\n",
    '"unterminated',
    '"unfinished\\\nnext "closed"\n',
    "@\\? 1e+ 4.2e-\n",
    "_a9\r\n//x\n",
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

    def test_non_ascii_is_explicitly_outside_slice(self):
        for source in (b"name \xc3\xa9", b"// \xc3\xa9", b'"\xc3\xa9"',
                       b'"escape \\\xc3"'):
            with self.subTest(source=source):
                run = subprocess.run(
                    [sys.executable, str(ROOT / "crank"), "run", str(DRIVER)],
                    input=source, capture_output=True, cwd=ROOT, timeout=10,
                )
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(b"ASCII source only", run.stdout)

    def test_source_limit_is_enforced(self):
        run = subprocess.run(
            [sys.executable, str(ROOT / "crank"), "run", str(DRIVER)],
            input=b"x" * (1024 * 1024 + 1), capture_output=True, cwd=ROOT, timeout=10,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(b"source exceeds 1 MiB", run.stdout)


if __name__ == "__main__":
    unittest.main()

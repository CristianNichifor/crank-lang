"""Check the lexer against the match-object lexer it replaced."""
import pathlib
import unittest
from array import array

from frontend import _PATTERN, NO_SYMBOL, Diagnostic, Token, lex, new_symbol_table

ROOT = pathlib.Path(__file__).resolve().parent.parent
EDGE_CASES = [
    "", '"abc', '"a\\"b" "\\', "x " + chr(0xE9) + " 1 // c\n\t\r\n",
    chr(0x663) + chr(0x664) + " 1.5e+3 2.e 3e @ # $ ~ `",
    "a/=b/c//d\n/", "->==!=<=>=+=-=*=/=<<>>..{}()[],:;.+=*/%<>!&|^-",
    chr(0x2028) + chr(0) + "\v\f",
]


def reference_lex(source, *, symbols=None, file="", _view=None):
    if symbols is None: symbols = new_symbol_table()
    tokens, diagnostics = [], []
    significant, significant_symbols = ([], array("I")) if _view is None else _view
    line, col = 1, 1
    for m in _PATTERN.finditer(source):
        kind = m.lastgroup
        start, end = m.span()
        if kind == "id" or kind == "op":
            symbol = symbols.find(m.group())
            if symbol is None: symbol = symbols.intern(m.group())
            t = Token(kind, symbols.texts[symbol], start, end, line, col, file)
            tokens.append(t); significant.append(t); significant_symbols.append(symbol)
            col += end - start
        elif kind == "space" or kind == "comment":
            tokens.append(Token(kind, m.group(), start, end, line, col, file))
            col += end - start
        elif kind == "nl":
            tokens.append(Token(kind, m.group(), start, end, line, col, file))
            line, col = line + 1, 1
        else:
            t = Token(kind, m.group(), start, end, line, col, file)
            tokens.append(t); significant.append(t); significant_symbols.append(NO_SYMBOL)
            if kind == "bad": diagnostics.append(Diagnostic("E001", f"Unexpected character {t.text!r}", t))
            col += end - start
    t = Token("eof", "<eof>", len(source), len(source), line, col, file)
    tokens.append(t); significant.append(t); significant_symbols.append(NO_SYMBOL)
    return tokens, diagnostics


def _run(lexer, source):
    symbols = new_symbol_table()
    view = ([], array("I"))
    tokens, diagnostics = lexer(source, symbols=symbols, file="f.crk", _view=view)
    return (tokens, diagnostics, view[0], list(view[1]), list(symbols.texts))


class LexerReferenceTests(unittest.TestCase):
    def assert_same(self, source, label):
        self.assertEqual(_run(lex, source), _run(reference_lex, source), label)

    def test_every_repository_source_lexes_identically(self):
        paths = sorted(p for p in ROOT.rglob("*.crk") if ".worktrees" not in p.relative_to(ROOT).parts)
        self.assertTrue(paths)
        for path in paths:
            self.assert_same(path.read_text(encoding="utf-8"), str(path))

    def test_edge_cases_lex_identically(self):
        for source in EDGE_CASES:
            self.assert_same(source, repr(source))


if __name__ == "__main__":
    unittest.main()

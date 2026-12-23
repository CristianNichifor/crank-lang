"""The serial scan of lex: line-bounded stretches change no token and lower its peak."""
import tracemalloc
import unittest
from array import array
from pathlib import Path
from unittest import mock

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import _PATTERN, _unexpected, NO_SYMBOL, Token, lex, new_symbol_table
from crank_lang.tooling import source_formatter

ROOT = Path(__file__).resolve().parents[1]
REAL = ["core/json.crk", "selfhost/parser.crk"]
_TRIVIA_KINDS = ("space", "nl", "comment")
E_ACUTE, FACE, ARABIC_THREE = chr(0xE9), chr(0x1F600), chr(0x663)
TRIVIA_INPUTS = [
    "", " ", "\n", "//", "// only", "// a\n// b", "\n\n\n", " \t\r\n\r\n  // c\r\n\n\t x", "x//c", "x // c\n\n\n    // d\n  y // e",
    "a\n\n  \n\t\n// " + E_ACUTE + FACE + "\n\n  b", "/ // /\n/", "a /\n/ b", "a\r\rb\r", "x  \n", "\n// end without newline",
    "fn f() {\n    // one\n    // two\n\n    return 1   // three\n}\n", '"s // not a comment" // comment\n"t"',
    '"open // \n next', "'\n'", "'\\\n'", '"\\\n"', "'a // b'\nq", "@ // $\n\v\f # ", ARABIC_THREE + " // " + ARABIC_THREE + "\n0x_ 1.5e+3\n",
    "let " + E_ACUTE + " = " + FACE + '\n  // ' + FACE + "\n\n\ty @\n",
]


def reference_lex(source, *, symbols=None, file="", _view=None, _lossless=True):
    """One match object per token, in the order of _LEXEMES, with a counted column."""
    if symbols is None: symbols = new_symbol_table()
    tokens, diagnostics = [], []
    significant, significant_symbols = ([], array("I")) if _view is None else _view
    line, col = 1, 1
    for m in _PATTERN.finditer(source):
        kind, (start, end) = m.lastgroup, m.span()
        t = Token(kind, m.group(), start, end, line, col, file)
        if kind not in _TRIVIA_KINDS:
            symbol = symbols.intern(t.text) if kind in {"id", "op"} else NO_SYMBOL
            significant.append(t); significant_symbols.append(symbol)
            if kind == "bad": diagnostics.append(_unexpected(t))
        tokens.append(t)
        line, col = (line + 1, 1) if kind == "nl" else (line, col + end - start)
    t = Token("eof", "<eof>", len(source), len(source), line, col, file)
    tokens.append(t); significant.append(t); significant_symbols.append(NO_SYMBOL)
    return tokens if _lossless else None, diagnostics


def run(lexer, source, lossless):
    symbols, view = new_symbol_table(), ([], array("I"))
    tokens, diagnostics = lexer(source, symbols=symbols, file="m.crk", _view=view, _lossless=lossless)
    return tokens, [d.issue() for d in diagnostics], view[0], list(view[1]), list(symbols.texts)


def module(rows):
    """Deterministic source with docs, trailing comments, blank lines, nested indentation and CRLF."""
    lines = ["module serial.scan", "", "", "// header " + E_ACUTE + "\t\r"]
    for i in range(rows):
        lines += [f"/// row {i}", f"// second comment line {i}", f"fn row_{i}(v: mut []u8, n: i32) -> Error!i32 {{",
                  f"    mut total: i32 = {i} + 0x{i:x} * {i}.5e-{i % 7} % 'a'   // trailing {i}", "",
                  f'        let s = "r{i} // inside \\"q\\" ' + FACE * (i % 2) + '"\r',
                  "\tif total <= n and n >= 0 { total <<= 1; v[0..1][0] |= ~1 & 3 ^ 4 }", "    return try f(mut v, total) catch 0", "}", ""]
    return "\n".join(lines)


class Counting:
    """Stands in for a compiled pattern and records every scan made through it."""
    def __init__(self, pattern): self.pattern, self.items, self.widths = pattern, 0, []
    def findall(self, source, start, cut):
        found = self.pattern.findall(source, start, cut)
        self.items += len(found); self.widths.append(cut - start)
        return found


def counted(source, lossless):
    with mock.patch.object(frontend, "_SPELLINGS", Counting(frontend._SPELLINGS)) as counter:
        lex(source, _lossless=lossless)
    return counter


class SerialLexTests(unittest.TestCase):
    def assert_same(self, source):
        for lossless in (True, False):
            self.assertEqual(run(lex, source, lossless), run(reference_lex, source, lossless), (lossless, source[:60]))

    def test_trivia_runs_keep_lines_columns_offsets_and_errors(self):
        for source in TRIVIA_INPUTS:
            self.assert_same(source)
        source = "a // c\r\n\n\t// d\n   b @\n// e"
        found = {t.text: (t.start, t.end, t.line, t.col) for t in run(lex, source, False)[2]}
        self.assertEqual(found, {"a": (0, 1, 1, 1), "b": (18, 19, 4, 4), "@": (20, 21, 4, 6), "<eof>": (26, 26, 5, 5)})
        self.assertEqual(run(lex, source, False)[1], [{"code": "E001", "message": "Unexpected character '@'", "line": 4, "column": 6,
                                                       "start": 20, "end": 21, "hint": ""}])

    def test_the_lossless_stream_still_spells_the_source_with_every_comment(self):
        source = module(30)
        tokens = lex(source)[0]
        self.assertEqual("".join(t.text for t in tokens[:-1]), source)
        self.assertEqual([t.text for t in tokens if t.kind == "comment"],
                         [line[line.index("//"):] for line in source.split("\n") if "//" in line and "inside" not in line])
        self.assertTrue(all(source[t.start:t.end] == t.text for t in tokens[:-1]))
        self.assertIsNone(lex(source, _lossless=False)[0])

    def test_generated_and_real_sources_lex_as_the_reference(self):
        self.assert_same(module(180))
        for name in REAL:
            self.assert_same((ROOT / name).read_text())

    def test_every_stretch_length_gives_the_same_tokens(self):
        sources = TRIVIA_INPUTS + [module(3), "x" * 50 + "\n" + " " * 50 + "// " + "c" * 50 + "\n\n\n" + '"' + "s" * 50 + '"']
        expected = [run(reference_lex, source, lossless) for source in sources for lossless in (True, False)]
        for chars in (1, 2, 3, 7, 64):
            with mock.patch.object(frontend, "_SCAN_CHARS", chars):
                actual = [run(lex, source, lossless) for source in sources for lossless in (True, False)]
            self.assertEqual(actual, expected, chars)

    def test_no_spelling_but_a_newline_holds_a_newline(self):
        # Ending a stretch after a newline is sound only while this holds.
        for source in TRIVIA_INPUTS + [module(5)]:
            for t in reference_lex(source)[0]:
                self.assertEqual("\n" in t.text, t.kind == "nl", (source[:40], t))

    def test_each_scan_reads_a_bounded_stretch_that_ends_with_a_line(self):
        source = module(200)
        longest = max(map(len, source.split("\n"))) + 1
        for lossless in (True, False):
            counter = counted(source, lossless)
            self.assertEqual(sum(counter.widths), len(source))
            self.assertEqual(counter.items, len(lex(source)[0]) - 1)
            self.assertGreater(len(counter.widths), 4)
            self.assertLessEqual(max(counter.widths), frontend._SCAN_CHARS + longest)
        self.assert_same("x" * (3 * frontend._SCAN_CHARS))            # one line longer than a stretch
        self.assert_same("\n" * (2 * frontend._SCAN_CHARS + 3) + "y")  # blank lines across stretches

    def test_bounded_stretches_lower_the_peak_of_a_scan(self):
        source = module(200)
        def peak(lossless):
            tracemalloc.start()
            try:
                kept = lex(source, _lossless=lossless)
                return tracemalloc.get_traced_memory()[1]
            finally: tracemalloc.stop()
        for lossless in (True, False):
            bounded = peak(lossless)
            with mock.patch.object(frontend, "_SCAN_CHARS", len(source)):
                whole = peak(lossless)
            self.assertLess(bounded, whole, lossless)

    def test_formatting_matches_the_reference_lexer(self):
        valid = "module m\n\n\n// note " + E_ACUTE + "\nfn  add(a:i32,b:i32)->i32{\n\n   // inner\n return a+b*2 // sum\n}\n"
        for source in (valid, (ROOT / REAL[0]).read_text()):
            actual = source_formatter.format_source(source)
            with mock.patch.object(frontend, "lex", reference_lex), mock.patch.object(source_formatter, "lex", reference_lex):
                expected = source_formatter.format_source(source)
            self.assertEqual(actual, expected)
            with mock.patch.object(frontend, "_SCAN_CHARS", 5):
                self.assertEqual(source_formatter.format_source(source), expected)


if __name__ == "__main__":
    unittest.main()

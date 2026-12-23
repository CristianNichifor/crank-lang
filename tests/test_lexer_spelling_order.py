"""The reordered spelling pattern and line-based columns lex exactly as the match-object lexer."""
import itertools
import json
import re
import unittest
from array import array
from unittest import mock

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import (_LEXEMES, _LONE_OPERATORS, _PATTERN, _SPELLING_ORDER, _SPELLINGS,
                                          _unexpected, Fault, NO_SYMBOL, Parser, Token, lex, new_symbol_table)
from crank_lang.tooling import source_formatter

UNICODE = [chr(0xE9), chr(0x663), chr(0x4E2D), chr(0x1F600), chr(0xD800), chr(0x2028), chr(0x85), chr(0xA0), chr(0)]
BAD_INPUTS = [
    "'", "''", "'ab'", "'\\q'", "'\\x4'", "'\\x41'", "'''", '"', '"abc', '"a\\"b" "\\', '"multi\nline"',
    "0x 0b2 0xZZ 1_000 1.2.3 1e 1e+ 0B1 0Xf 2.e 3e", "@ # $ ` ? \\", "a\r\nb\rc\n\n\td", "/", "//", "x //", "a/=b/c//d\n/",
    chr(0x663) + chr(0x664) + " 1.5e+3 " + chr(0x2028) + chr(0) + "\v\f",
    "fn f() { let " + chr(0xE9) + " = " + chr(0x1F600) + ' "' + chr(0x1F600) + 'x" // ' + chr(0x4E2D) + "\n  y @ " + chr(0xD800) + " }",
    "<<= >>= << >> < <= .. ... . &= |= ^= ~ ! != %= % - -> -= --",
]


def reference_lex(source, *, symbols=None, file="", _view=None, _lossless=True):
    """The lexer before findall: one match object per token, kind from the named group."""
    if symbols is None: symbols = new_symbol_table()
    tokens, diagnostics = [], []
    significant, significant_symbols = ([], array("I")) if _view is None else _view
    line, col = 1, 1
    for m in _PATTERN.finditer(source):
        kind, (start, end) = m.lastgroup, m.span()
        if kind == "id" or kind == "op":
            symbol = symbols.intern(m.group())
            t = Token(kind, symbols.texts[symbol], start, end, line, col, file)
            tokens.append(t); significant.append(t); significant_symbols.append(symbol)
        elif kind in {"space", "comment", "nl"}:
            tokens.append(Token(kind, m.group(), start, end, line, col, file))
        else:
            t = Token(kind, m.group(), start, end, line, col, file)
            tokens.append(t); significant.append(t); significant_symbols.append(NO_SYMBOL)
            if kind == "bad": diagnostics.append(_unexpected(t))
        line, col = (line + 1, 1) if kind == "nl" else (line, col + end - start)
    t = Token("eof", "<eof>", len(source), len(source), line, col, file)
    tokens.append(t); significant.append(t); significant_symbols.append(NO_SYMBOL)
    return tokens if _lossless else None, diagnostics


def run(lexer, source, lossless=True):
    symbols, view = new_symbol_table(), ([], array("I"))
    tokens, diagnostics = lexer(source, symbols=symbols, file="m.crk", _view=view, _lossless=lossless)
    return tokens, diagnostics, view[0], list(view[1]), list(symbols.texts)


def large_module(rows):
    """A deterministic module of more than 3 * rows lines covering every token kind."""
    lines = ["module bench.large", 'import "core:text"', "", "// " + chr(0xE9) + chr(0x1F600) + " header\t\r"]
    for i in range(rows):
        lines += [f"/// row {i} " + chr(0x4E2D) * (i % 3),
                  f"export fn row_{i}(comptime T: Type, v: mut []u8, n: i32) -> Error!i32 {{",
                  f"\tmut total: i32 = {i} + 0x{i:x} - 0b{i % 4:b} * {i}.5e-{i % 7} % 'a' + '\\x{i % 256:02x}' + '\\n'",
                  f'    let s = "r{i} \\"q\\" \\x41 ' + chr(0x1F600) * (i % 2) + '"   // trailing ' + chr(0xE9),
                  "    if total <= n and n >= 0 or total != n { total <<= 1; total >>= 2; v[0..1][0] |= ~1 & 3 ^ 4 }",
                  "    return try f(mut v, total) catch 0", "}", ""]
    return "\n".join(lines)


class SpellingOrderTests(unittest.TestCase):
    def assert_same(self, source):
        for lossless in (True, False):
            self.assertEqual(run(lex, source, lossless), run(reference_lex, source, lossless), repr(source[:60]))

    def test_the_reordered_pattern_holds_every_lexeme_once(self):
        lexemes = dict(_LEXEMES)
        self.assertEqual(_PATTERN.pattern, "|".join(f"(?P<{kind}>{pattern})" for kind, pattern in _LEXEMES))
        self.assertEqual(sorted(k for k in _SPELLING_ORDER if k in lexemes), sorted(lexemes))
        self.assertEqual([k for k in _SPELLING_ORDER if k not in lexemes], [_LONE_OPERATORS])
        self.assertEqual(_SPELLING_ORDER[-1], "bad")
        self.assertLess(_SPELLING_ORDER.index("comment"), _SPELLING_ORDER.index("op"))
        self.assertEqual(_SPELLINGS.groups, 0)

    def test_lone_operators_begin_no_other_spelling(self):
        operators = [re.sub(r"\\(.)", r"\1", text) for text in lexemes_of("op") if not text.startswith("[")]
        for char in map(chr, range(0x80)):
            if re.fullmatch(_LONE_OPERATORS, char):
                self.assertEqual(_PATTERN.fullmatch(char).lastgroup, "op", char)
                self.assertFalse([text for text in operators if text.startswith(char)], char)
                for other in map(chr, range(0x80)):
                    self.assertEqual(_PATTERN.match(char + other).group(), char, char + other)

    def test_large_generated_module_lexes_identically(self):
        source = large_module(1500)
        self.assertGreater(source.count("\n"), 10_000)
        self.assert_same(source)
        tokens = lex(source)[0]
        self.assertEqual("".join(t.text for t in tokens[:-1]), source)
        self.assertEqual({t.kind for t in tokens}, {"space", "comment", "nl", "number", "string", "id", "op", "eof"})

    def test_unicode_offsets_count_code_points(self):
        source = "a" + chr(0x1F600) + chr(0xE9) + " b\n" + chr(0x4E2D) + '"' + chr(0x1F600) + '" c // ' + chr(0xE9) + "\r\n\td"
        self.assert_same(source)
        found = {t.text: (t.start, t.end, t.line, t.col) for t in lex(source)[0]}
        self.assertEqual(found["b"], (4, 5, 1, 5))
        self.assertEqual(found[chr(0x4E2D)], (6, 7, 2, 1))
        self.assertEqual(found["c"], (11, 12, 2, 6))
        self.assertEqual(found["d"], (20, 21, 3, 2))
        self.assertEqual(found["<eof>"], (21, 21, 3, 3))

    def test_every_short_string_lexes_identically(self):
        ascii_chars = [chr(i) for i in range(0x80)]
        for pair in itertools.product(ascii_chars + UNICODE, repeat=2):
            self.assert_same("".join(pair))
        for triple in itertools.product("a0x.e'\"/\\\n =<>-+&|!{~", repeat=3):
            self.assert_same("".join(triple))

    def test_bad_input_diagnostics_are_identical(self):
        reported = 0
        for source in BAD_INPUTS:
            self.assert_same(source)
            diagnostics = lex(source, file="bad.crk")[1]
            expected = reference_lex(source, file="bad.crk")[1]
            self.assertEqual([d.issue() for d in diagnostics], [d.issue() for d in expected])
            reported += len(diagnostics)
        self.assertGreater(reported, 20)

    def test_parsing_and_formatting_match_the_reference_lexer(self):
        def outcome(source):
            results = []
            for lossless in (True, False):
                parser = Parser(source, file="m.crk", _lossless=lossless)
                try: tree = json.dumps(parser.program().dump(), sort_keys=True, default=repr)
                except Fault as fault: tree = ("fault", fault.diagnostic.issue())
                results.append((tree, [d.issue() for d in parser.diagnostics], parser.pos, parser.tokens, list(parser.token_symbols)))
            try: results.append(source_formatter.format_source(source))
            except Fault as fault: results.append(("fault", fault.diagnostic.issue()))
            return results
        valid = "module m\n\n// note " + chr(0xE9) + "\nfn  add(a:i32,b:i32)->i32{return a+b*2}\n\ntest \"t\" { assert_equal(add(1,2),5) }\n"
        for source in [valid, large_module(40), *BAD_INPUTS]:
            actual = outcome(source)
            with mock.patch.object(frontend, "lex", reference_lex), mock.patch.object(source_formatter, "lex", reference_lex):
                expected = outcome(source)
            self.assertEqual(actual, expected, repr(source[:60]))
        self.assertIsInstance(outcome(valid)[2], str)


def lexemes_of(kind):
    """Split a lexeme pattern at its top-level alternation bars."""
    parts, depth, current, pattern, at = [], 0, "", dict(_LEXEMES)[kind], 0
    while at < len(pattern):
        char = pattern[at]
        if char == "\\": current += pattern[at:at + 2]; at += 2; continue
        if char in "([": depth += 1
        if char in ")]": depth -= 1
        if char == "|" and depth == 0: parts.append(current); current = ""
        else: current += char
        at += 1
    return parts + [current]


if __name__ == "__main__":
    unittest.main()

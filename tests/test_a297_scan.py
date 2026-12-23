"""The quoted lexemes of lex: the unrolled string and quote patterns spell exactly what the alternating ones did."""
import itertools
import re
import unittest
from array import array
from pathlib import Path

from crank_lang.frontend.frontend import (_LEXEMES, _SPELLINGS, _string_value, _unexpected, Fault, NO_SYMBOL, Token, lex,
                                          new_symbol_table)

ROOT = Path(__file__).resolve().parents[1]
E_ACUTE, FACE, CJK, SURROGATE = chr(0xE9), chr(0x1F600), chr(0x4E2D), chr(0xD800)
# The quoted lexemes as they were written before: one alternation per character.
BEFORE = {"string": r'"(?:\\.|[^"\\\n])*"', "bad": r"'(?:\\.|[^'\\\n])*'|."}
ORACLE = re.compile("|".join(f"(?P<{kind}>{BEFORE.get(kind, pattern)})" for kind, pattern in _LEXEMES))
QUOTED = [
    '""', '"a"', '"\\""', '"\\\\"', '"\\\\\\""', '"a\\"b" "\\', '"\\', '"\\\n"', '"open', '"open\nnext"', '"a\rb"', '"\\\r"',
    '"\\x41\\0\\u00e9\\n\\t\\/\\b\\f\\r"', '"\\xZZ"', '"\\x4"', '"\\q"', '"\\01"', '"\\xc3\\xa9"', '"\\xff"', '"\\\\x41"', '"\\ud83d\\ude00"',
    '"' + FACE + CJK + E_ACUTE + '"', '"' + SURROGATE + '"', '"\\' + FACE + '"', '"\x00\x7f\x85\u2028\u2029\v\f"', '"\\\u2028"',
    '"s // not a comment" // "c"\n"t"', '"\'"', "'\"'", '"a" "b""c"', '"""', '""""', '"\\"\\"\\"', "x\"y\"z'w'0",
    "''", "'a'", "'ab'", "'\\''", "'\\\\'", "'\\\\\\''", "'\\'", "'\\", "'\\\n'", "'open", "'a\nb'", "'\\q'", "'\\x4'", "'\\x41'", "'\\xfF'",
    "'\\0'", "'\\n'", "' '", "'~'", "'\x7f'", "'" + E_ACUTE + "'", "'" + FACE + "'", "'\\" + FACE + "'", "'\\x411'", "'''", "''''",
    "'a' 'b''c'", "'\\'\\'\\'", "'a\\'b' '\\", "'\r'", "'a\\\r'", "'\u2028'", "'//'", "// 'a \"b\n'c' \"d\"",
]


def reference_lex(source, *, symbols=None, file="", _view=None, _lossless=True):
    """One match object per token through the alternating patterns, with a counted column."""
    if symbols is None: symbols = new_symbol_table()
    tokens, diagnostics = [], []
    significant, significant_symbols = ([], array("I")) if _view is None else _view
    line, col = 1, 1
    for m in ORACLE.finditer(source):
        kind, (start, end) = m.lastgroup, m.span()
        t = Token(kind, m.group(), start, end, line, col, file)
        if kind not in ("space", "nl", "comment"):
            significant.append(t); significant_symbols.append(symbols.intern(t.text) if kind in ("id", "op") else NO_SYMBOL)
            if kind == "bad": diagnostics.append(_unexpected(t))
        tokens.append(t)
        line, col = (line + 1, 1) if kind == "nl" else (line, col + end - start)
    t = Token("eof", "<eof>", len(source), len(source), line, col, file)
    tokens.append(t); significant.append(t); significant_symbols.append(NO_SYMBOL)
    return tokens if _lossless else None, diagnostics


def run(lexer, source, lossless):
    symbols, view = new_symbol_table(), ([], array("I"))
    tokens, diagnostics = lexer(source, symbols=symbols, file="m.crk", _view=view, _lossless=lossless)
    return tokens, [d.issue() for d in diagnostics], [d.hint for d in diagnostics], view[0], list(view[1]), list(symbols.texts)


def value(token):
    try: return _string_value(token)
    except Fault as fault: return ("fault", fault.diagnostic.issue())
    except ValueError as error: return ("error", str(error))


class QuotedLexemeTests(unittest.TestCase):
    def assert_same(self, source):
        for lossless in (True, False):
            self.assertEqual(run(lex, source, lossless), run(reference_lex, source, lossless), (lossless, source[:60]))

    def test_only_the_quoted_lexemes_are_respelled(self):
        lexemes = dict(_LEXEMES)
        self.assertEqual(set(BEFORE), {"string", "bad"})
        self.assertTrue(all(lexemes[kind] != pattern for kind, pattern in BEFORE.items()))
        # Each step of the new loops takes a single run or one escape, so a quote is read without an alternation per character.
        self.assertNotIn("|", lexemes["string"])
        self.assertEqual(lexemes["bad"].count("|"), 1)
        self.assertEqual(_SPELLINGS.groups, 0)

    def test_every_short_text_of_quotes_escapes_and_newlines_spells_the_same(self):
        for size in range(1, 7):
            for chars in itertools.product('"\'\\\na0', repeat=size):
                source = "".join(chars)
                self.assertEqual(_SPELLINGS.findall(source), [m.group() for m in ORACLE.finditer(source)], repr(source))
        for size in range(1, 5):
            for chars in itertools.product('"\'\\\nx/ ', repeat=size):
                self.assert_same("".join(chars))

    def test_unusual_escapes_and_unicode_keep_spelling_offsets_values_and_errors(self):
        for text in QUOTED:
            for source in (text, f"a {text} b\n{text}", f"{FACE}{text}{E_ACUTE} // {text}\n\t{text}{text}"):
                self.assert_same(source)
                tokens = lex(source)[0]
                self.assertEqual("".join(t.text for t in tokens[:-1]), source)
                self.assertTrue(all(source[t.start:t.end] == t.text for t in tokens[:-1]))
                self.assertEqual([value(t) for t in tokens if t.kind == "string"],
                                 [value(t) for t in reference_lex(source)[0] if t.kind == "string"])

    def test_known_strings_and_quotes(self):
        kinds = lambda source: [(t.kind, t.text, t.start, t.end, t.line, t.col) for t in lex(source)[0][:-1]]
        self.assertEqual(kinds('"a\\"b" "\\'), [("string", '"a\\"b"', 0, 6, 1, 1), ("space", " ", 6, 7, 1, 7),
                                               ("bad", '"', 7, 8, 1, 8), ("bad", "\\", 8, 9, 1, 9)])
        self.assertEqual(kinds('"\\\n"x"'), [("bad", '"', 0, 1, 1, 1), ("bad", "\\", 1, 2, 1, 2), ("nl", "\n", 2, 3, 1, 3),
                                             ("string", '"x"', 3, 6, 2, 1)])
        self.assertEqual(kinds("'\\''"), [("number", "'\\''", 0, 4, 1, 1)])
        self.assertEqual(kinds("'a\\'b' '"), [("bad", "'a\\'b'", 0, 6, 1, 1), ("space", " ", 6, 7, 1, 7), ("bad", "'", 7, 8, 1, 8)])
        self.assertEqual(kinds(f'"{FACE}\\{CJK}" x'), [("string", f'"{FACE}\\{CJK}"', 0, 5, 1, 1), ("space", " ", 5, 6, 1, 6), ("id", "x", 6, 7, 1, 7)])
        self.assertEqual([d.issue() for d in lex("\n 'ab\\'c' \"open")[1]], [
            {"code": "E001", "message": "'ab\\'c' is not a byte literal", "line": 2, "column": 2, "start": 2, "end": 9,
             "hint": lex("'ab'")[1][0].hint},
            {"code": "E001", "message": "Unexpected character '\"'", "line": 2, "column": 10, "start": 10, "end": 11, "hint": ""}])
        string = lex('"\\x41\\0\\u00e9\\n' + FACE + '"')[0][0]
        self.assertEqual((string.kind, _string_value(string)), ("string", "A\0" + E_ACUTE + "\n" + FACE))
        self.assertEqual(value(lex('"\\xff"')[0][0])[1]["message"], "The string is not valid UTF-8: byte 0 is \\xff")
        self.assertEqual(value(lex('"\\xZZ"')[0][0])[1]["message"], "Invalid string escape")

    def test_long_quotes_and_open_quotes_stay_one_pass(self):
        escapes, wide, slashes = '\\"a' * 20000, "s" + E_ACUTE * 30000, "\\\\" * 30000
        for quote in '"\'':
            # An open quote is read again from each escaped quote after it, here as before, so that case stays short.
            for source in (f"{quote}{escapes}{quote} x", f"{quote}{escapes[:900]} x\ny", f"{quote}{wide}{quote}{quote}{wide}\n{quote}{wide}\\",
                           (f"{quote}open \\{quote} " * 40 + "\n") * 3, f"{quote}{slashes}", f"{quote}{slashes}\\{quote}"):
                self.assert_same(source)
        closed = lex(f'"{escapes}" x', _lossless=False)
        self.assertEqual(closed[1], [])

    def test_real_sources_lex_as_the_alternating_patterns(self):
        for name in ("core/json.crk", "core/format.crk", "applications/config_check/main.crk"):
            source = (ROOT / name).read_text()
            self.assertIn('"', source)
            self.assert_same(source)


if __name__ == "__main__":
    unittest.main()

"""Stretch boundaries of lex: CRLF, Unicode, long lines and invalid input, in both token modes."""
import json
import unittest
from array import array
from pathlib import Path
from unittest import mock

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import _PATTERN, _unexpected, Fault, NO_SYMBOL, Parser, Token, lex, new_symbol_table

E_ACUTE, FACE, CJK = chr(0xE9), chr(0x1F600), chr(0x4E2D)
# Characters str.splitlines ends a line at, which are no newline to the lexer.
OTHER_BREAKS = "\v\f\x1c\x1d\x1e\x85\u2028\u2029"
STRETCHES = (1, 2, 3, 4, 5, 7, 8, 13, 31, 64)


def reference_lex(source, *, symbols=None, file="", _view=None, _lossless=True):
    """One match object per token over the whole source, with a counted column."""
    if symbols is None: symbols = new_symbol_table()
    tokens, diagnostics = [], []
    significant, significant_symbols = ([], array("I")) if _view is None else _view
    line, col = 1, 1
    for m in _PATTERN.finditer(source):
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
    return tokens, [d.issue() for d in diagnostics], view[0], list(view[1]), list(symbols.texts)


class Counted(str):
    """A source that records each search for the end of a stretch."""
    def find(self, *arguments):
        self.searches.append(arguments)
        return str.find(self, *arguments)


class Scans:
    """Stands in for the compiled spellings and records the bounds of every scan."""
    def __init__(self, pattern): self.pattern, self.bounds = pattern, []
    def findall(self, source, start, cut):
        self.bounds.append((start, cut))
        return self.pattern.findall(source, start, cut)


def scans_of(source, lossless, chars):
    with mock.patch.object(frontend, "_SPELLINGS", Scans(frontend._SPELLINGS)) as scans, \
            mock.patch.object(frontend, "_SCAN_CHARS", chars):
        lex(source, _lossless=lossless)
    return scans.bounds


class StretchBoundaryTests(unittest.TestCase):
    def assert_every_stretch(self, source, stretches=STRETCHES):
        """Every stretch length gives the reference tokens, spans, symbols and diagnostics in both modes."""
        expected = {lossless: run(reference_lex, source, lossless) for lossless in (True, False)}
        self.assertEqual(expected[True][1:], expected[False][1:])
        for chars in (*stretches, frontend._SCAN_CHARS, len(source) + 1):
            with mock.patch.object(frontend, "_SCAN_CHARS", chars):
                for lossless in (True, False):
                    self.assertEqual(run(lex, source, lossless), expected[lossless], (chars, lossless, source[:40]))
        return expected[True]

    def test_significant_view_shares_only_symbol_lookups_across_stretches(self):
        source = 'name / name /= name // name\r\nname "name" 0 0 @ @\n'
        for extra in (None, "other"):
            symbols = new_symbol_table()
            if extra: symbols.intern(extra)
            symbols.find = mock.Mock(wraps=symbols.find)
            view = ([], array("I"))
            with mock.patch.object(frontend, "_SCAN_CHARS", 1):
                _, diagnostics = lex(source, symbols=symbols, _view=view, _lossless=False)
            self.assertEqual([call.args[0] for call in symbols.find.call_args_list], ["name", "/", "/="])
            self.assertEqual([d.token.start for d in diagnostics], [source.index("@"), source.rindex("@")])
            names = [token for token in view[0] if token.text == "name"]
            self.assertEqual(len({id(t) for t in names}), 4)
            self.assertTrue(all(t.text is symbols.text(view[1][0]) for t in names))
            self.assertEqual(view[1][0], frontend.FIXED_SYMBOL_COUNT + int(extra is not None))
            self.assertEqual(list(view[1][-6:]), [NO_SYMBOL] * 6)

    def test_lossless_editor_inputs_reuse_symbols_and_keep_fresh_tokens(self):
        root = Path(__file__).resolve().parents[1]
        for module in ("applications/formatter/syntax/parser.crk", "applications/build_tool/main.crk"):
            with self.subTest(module=module):
                source = (root / module).read_text(encoding="utf-8")
                symbols, view = new_symbol_table(), ([], array("I"))
                symbols.find = mock.Mock(wraps=symbols.find)
                tokens, diagnostics = lex(source, symbols=symbols, file="m.crk", _view=view)
                self.assertEqual((tokens, [d.issue() for d in diagnostics], view[0], list(view[1]), list(symbols.texts)),
                                 run(reference_lex, source, True))
                self.assertEqual(len(set(map(id, tokens))), len(tokens))
                named = [t for t in tokens if t.kind in {"id", "op"}]
                self.assertLess(symbols.find.call_count, len(named) // 2)

    def test_standalone_lexer_does_not_build_a_discarded_parser_view(self):
        source = 'name // comment\nname + 42 @'
        expected = run(reference_lex, source, True)
        with mock.patch.object(frontend, "array", side_effect=AssertionError("unused symbol array")):
            tokens, diagnostics = lex(source, file="m.crk")
            self.assertEqual((tokens, [d.issue() for d in diagnostics]), expected[:2])
            symbols = new_symbol_table()
            with mock.patch.object(frontend, "Token", wraps=Token) as token:
                tokens, diagnostics = lex(source, file="m.crk", symbols=symbols, _lossless=False)
            self.assertEqual([call.args[0] for call in token.call_args_list], ["bad"])
            self.assertIsNone(tokens)
            self.assertEqual([d.issue() for d in diagnostics], expected[1])
            self.assertEqual(list(symbols.texts), expected[4])

    def test_classification_carry_limit_and_symbol_order(self):
        for count in (frontend._CLASSIFIED_CARRY, frontend._CLASSIFIED_CARRY + 1):
            source = " ".join(f"v{i}" for i in range(count)) + "\nv0 v0 @\nv0\n"
            symbols = new_symbol_table()
            view = ([], array("I"))
            symbols.find = mock.Mock(wraps=symbols.find)
            with mock.patch.object(frontend, "_SCAN_CHARS", 1):
                _, diagnostics = lex(source, symbols=symbols, _view=view, _lossless=False)
            self.assertEqual(symbols.find.call_count, count + int(count > frontend._CLASSIFIED_CARRY))
            self.assertEqual([d.token.start for d in diagnostics], [source.index("@")])
            self.assertEqual(list(view[1][-5:]), [view[1][0], view[1][0], NO_SYMBOL, view[1][0], NO_SYMBOL])
            self.assert_every_stretch(source, (1, 7))

    def test_store_source_reuses_classifications_without_changing_tokens(self):
        source = (Path(__file__).resolve().parents[1] / "applications/kv/store.crk").read_text(encoding="utf-8")
        expected = run(reference_lex, source, False)
        counts = []
        for limit in (0, frontend._CLASSIFIED_CARRY):
            symbols = new_symbol_table()
            symbols.find = mock.Mock(wraps=symbols.find)
            view = ([], array("I"))
            with mock.patch.object(frontend, "_CLASSIFIED_CARRY", limit):
                tokens, diagnostics = lex(source, file="m.crk", symbols=symbols, _view=view, _lossless=False)
            self.assertEqual((tokens, [d.issue() for d in diagnostics], view[0], list(view[1]), list(symbols.texts)),
                             expected)
            counts.append(symbols.find.call_count)
        self.assertLess(counts[1], counts[0])

    def test_the_stretch_length_is_a_positive_count_of_characters(self):
        self.assertIsInstance(frontend._SCAN_CHARS, int)
        self.assertGreater(frontend._SCAN_CHARS, 0)

    def test_crlf_keeps_the_carriage_return_as_space_before_the_newline(self):
        source = "fn f() {\r\n\treturn 1 // one\r\n}\r\n\r\n\r\nlet a = \"s\"\r\n// tail\r"
        tokens, diagnostics, significant, _, _ = self.assert_every_stretch(source)
        self.assertEqual(diagnostics, [])
        self.assertEqual("".join(t.text for t in tokens[:-1]), source)
        self.assertEqual([(t.start, t.line, t.col) for t in tokens if t.kind == "nl"],
                         [(9, 1, 10), (27, 2, 18), (30, 3, 3), (32, 4, 2), (34, 5, 2), (47, 6, 13)])
        # A comment takes the carriage return that ends its line; elsewhere it is space.
        self.assertEqual([t.text for t in tokens if t.kind == "comment"], ["// one\r", "// tail\r"])
        self.assertEqual([t.text for t in tokens if t.kind == "space" and "\r" in t.text], ["\r", "\r", "\r", "\r", "\r"])
        self.assertEqual([(t.text, t.line, t.col) for t in significant if t.text in ("return", "}", "let", "<eof>")],
                         [("return", 2, 2), ("}", 3, 1), ("let", 6, 1), ("<eof>", 7, 9)])

    def test_a_lone_carriage_return_ends_no_line_and_no_stretch(self):
        source = "a\rb\r\rc\n\rd"
        tokens, _, significant, _, _ = self.assert_every_stretch(source)
        self.assertEqual([(t.text, t.line, t.col) for t in significant], [("a", 1, 1), ("b", 1, 3), ("c", 1, 6), ("d", 2, 2), ("<eof>", 2, 3)])
        for lossless in (True, False):
            self.assertEqual(scans_of(source, lossless, 1), [(0, 7), (7, 9)])

    def test_crlf_and_lf_sources_differ_only_by_the_carriage_returns(self):
        lf = "module m\n\nfn add(a: i32, b: i32) -> i32 {\n    return a + b // sum\n}\n" * 40
        crlf = lf.replace("\n", "\r\n")
        for chars in (3, 64, frontend._SCAN_CHARS):
            with mock.patch.object(frontend, "_SCAN_CHARS", chars):
                plain, returned = run(lex, lf, False), run(lex, crlf, False)
            self.assertEqual([(t.kind, t.text, t.line) for t in returned[2]], [(t.kind, t.text, t.line) for t in plain[2]])
            self.assertEqual(returned[3:], plain[3:])
            # Only a trailing comment takes a carriage return into the column of what follows: nothing follows it on its line.
            self.assertEqual([t.col for t in returned[2][:-1]], [t.col for t in plain[2][:-1]])
        self.assert_every_stretch(crlf, (1, 5, 64))

    def test_offsets_and_columns_count_code_points(self):
        source = f'let {E_ACUTE} = "{FACE}{CJK}" // {FACE}\n\t"{E_ACUTE}{FACE}" {FACE} x\n{CJK}{CJK} y'
        tokens, diagnostics, significant, symbols, _ = self.assert_every_stretch(source)
        self.assertEqual("".join(t.text for t in tokens[:-1]), source)
        self.assertTrue(all(source[t.start:t.end] == t.text for t in tokens[:-1]))
        self.assertEqual([(t.kind, t.text, t.start, t.end, t.line, t.col) for t in significant if t.kind in ("bad", "string")], [
            ("bad", E_ACUTE, 4, 5, 1, 5), ("string", f'"{FACE}{CJK}"', 8, 12, 1, 9), ("string", f'"{E_ACUTE}{FACE}"', 19, 23, 2, 2),
            ("bad", FACE, 24, 25, 2, 7), ("bad", CJK, 28, 29, 3, 1), ("bad", CJK, 29, 30, 3, 2)])
        self.assertEqual([(d["message"], d["line"], d["column"], d["start"], d["end"]) for d in diagnostics], [
            (f"Unexpected character {E_ACUTE!r}", 1, 5, 4, 5), (f"Unexpected character {FACE!r}", 2, 7, 24, 25),
            (f"Unexpected character {CJK!r}", 3, 1, 28, 29), (f"Unexpected character {CJK!r}", 3, 2, 29, 30)])
        self.assertEqual(sum(symbol != NO_SYMBOL for symbol in symbols), 4)   # let, =, x, y

    def test_only_a_line_feed_ends_a_line_or_a_stretch(self):
        for mark in OTHER_BREAKS:
            source = f'a // c{mark}d e\n"s{mark}t" b {mark} z\n'
            tokens, diagnostics, significant, _, _ = self.assert_every_stretch(source, (1, 2, 3, 5, 9))
            self.assertEqual([t.text for t in tokens if t.kind in ("comment", "string")], [f"// c{mark}d e", f'"s{mark}t"'], repr(mark))
            self.assertEqual([(t.text, t.line, t.col) for t in significant][-3:], [(mark, 2, 9), ("z", 2, 11), ("<eof>", 3, 1)], repr(mark))
            self.assertEqual([(d["line"], d["column"], d["start"], d["end"]) for d in diagnostics], [(2, 9, 19, 20)], repr(mark))
            for lossless in (True, False):
                self.assertEqual(scans_of(source, lossless, 1), [(0, 11), (11, 23)], repr(mark))

    def test_a_token_longer_than_a_stretch_is_one_token(self):
        chars = frontend._SCAN_CHARS
        wide = 3 * chars + 17
        cases = {"id": "x" * wide, "comment": "// " + (FACE + " c") * wide, "string": '"' + ("s " + E_ACUTE) * wide + '"',
                 "space": " \t" * wide, "number": "7" * wide}
        for kind, text in cases.items():
            source = f"a\n{text}\nb @\n"
            for lossless in (True, False):
                self.assertEqual(run(lex, source, lossless), run(reference_lex, source, lossless), (kind, lossless))
            token = lex(source)[0][2]
            self.assertEqual((token.kind, token.start, token.end, token.line, token.col), (kind, 2, 2 + len(text), 2, 1))
            last = lex(source, _lossless=False)[1][0].issue()
            self.assertEqual((last["line"], last["column"], last["start"]), (3, 3, len(text) + 5))

    def test_a_line_longer_than_a_stretch_is_read_once_in_one_scan(self):
        chars = 64
        line = " ".join(f'f{i}(a, {i}) + "s {i}" // not yet' if i == 40 else f'f{i}(a, {i}) + "s {i}";' for i in range(41))
        self.assertGreater(len(line), 9 * chars)
        source = Counted(f"x = 1\n{line}\ny = 2\n{line}")
        self.assert_every_stretch(str(source), (1, 7, chars))
        for lossless in (True, False):
            source.searches = []
            with mock.patch.object(frontend, "_SPELLINGS", Scans(frontend._SPELLINGS)) as scans, mock.patch.object(frontend, "_SCAN_CHARS", chars):
                lex(source, _lossless=lossless)
            # Each stretch starts where the last ended, so every character is scanned exactly once.
            second = len(line) + 7
            self.assertEqual(scans.bounds, [(0, second), (second, len(source))])
            self.assertEqual(source.searches, [("\n", chars), ("\n", second + chars)])

    def test_scans_and_searches_grow_with_the_source_not_with_its_lines(self):
        chars = frontend._SCAN_CHARS
        for text in ("x = 1\n" * 1999, "\n" * 1999 + "x", "y" * (5 * chars), ("z" * (chars - 1) + "\n") * 4, ("w" * chars + "\n") * 4):
            source = Counted(text)
            for lossless in (True, False):
                source.searches = []
                with mock.patch.object(frontend, "_SPELLINGS", Scans(frontend._SPELLINGS)) as scans:
                    lex(source, _lossless=lossless)
                self.assertEqual(len(source.searches), len(scans.bounds))
                self.assertLessEqual(len(scans.bounds), len(text) // (chars + 1) + 1)
                self.assertEqual(scans.bounds[0][0], 0)
                self.assertEqual(scans.bounds[-1][1], len(text))
                self.assertTrue(all(end == start for (_, end), (start, _) in zip(scans.bounds, scans.bounds[1:])))
                self.assertTrue(all(text[cut - 1] == "\n" and cut - start > chars for start, cut in scans.bounds[:-1]))

    def test_invalid_input_keeps_its_spans_and_order_at_every_stretch(self):
        source = ("a @ $\r\n"                      # two bad characters before CRLF
                  "\"open // not a comment\n"      # an open string: a bad quote, then words, an operator and a comment
                  "'xy' 'z\n"                      # a quoted non-byte, then an open quote
                  "'\\\n' 0x_ # `\n"               # a quote that the newline leaves open, twice
                  f"{FACE}'{E_ACUTE}' \\ ?\n"
                  "\"\\\n\"")                      # an escape cannot take the newline
        tokens, diagnostics, significant, _, _ = self.assert_every_stretch(source, tuple(range(1, 40)))
        self.assertEqual([(d["start"], d["end"], d["line"], d["column"]) for d in diagnostics], [
            (2, 3, 1, 3), (4, 5, 1, 5), (7, 8, 2, 1), (30, 34, 3, 1), (35, 36, 3, 6), (38, 39, 4, 1), (39, 40, 4, 2),
            (41, 42, 5, 1), (47, 48, 5, 7), (49, 50, 5, 9), (51, 52, 6, 1), (52, 55, 6, 2), (56, 57, 6, 6), (58, 59, 6, 8),
            (60, 61, 7, 1), (61, 62, 7, 2), (63, 64, 8, 1)])
        self.assertEqual([d["message"] for d in diagnostics][3], "'xy' is not a byte literal")
        self.assertEqual([t.text for t in significant if t.kind == "bad"], [source[d["start"]:d["end"]] for d in diagnostics])
        self.assertEqual([t.text for t in tokens if t.kind == "comment"], ["// not a comment"])
        self.assertEqual([(t.text, t.line, t.col) for t in significant if t.kind == "number"], [("0x_", 5, 3)])

    def test_a_long_run_of_invalid_input_reports_each_span_once(self):
        source = "\n".join(f"a{i} @ 'q{i}' \"open {i}\r\n  # {FACE} 0x_{i}" for i in range(60))
        _, diagnostics, significant, _, _ = self.assert_every_stretch(source, (1, 6, 50, 200))
        self.assertEqual(len(diagnostics), 5 * 60)
        self.assertEqual([d["start"] for d in diagnostics], sorted({d["start"] for d in diagnostics}))
        self.assertEqual([(d["line"], d["column"]) for d in diagnostics[:5]], [(1, 4), (1, 6), (1, 11), (2, 3), (2, 5)])
        self.assertEqual(len(significant), 1 + 9 * 60)

    def test_both_modes_share_one_view_and_one_symbol_order(self):
        source = ("module m\r\n\r\n/// doc " + E_ACUTE + "\nfn add(a: i32, b: i32) -> i32 {\n    return a + b * 0x1f % 'a' // sum\r\n}\n"
                  "let s = \"" + FACE + " \\\" q\" @\n") * 12
        for chars in (1, 9, 64, frontend._SCAN_CHARS):
            with mock.patch.object(frontend, "_SCAN_CHARS", chars):
                full, view = run(lex, source, True), run(lex, source, False)
            self.assertIsNone(view[0])
            self.assertEqual(full[1:], view[1:], chars)
            self.assertEqual([t for t in full[0] if t.kind not in ("space", "nl", "comment")], view[2], chars)
            self.assertEqual(view[4][len(new_symbol_table().texts):], ["m", "add", "a", "i32", "b", "s"], chars)

    def test_parsing_does_not_depend_on_the_stretch_length(self):
        valid = ("module m\r\n\r\n// note " + E_ACUTE + "\r\nfn add(a: i32, b: i32) -> i32 {\r\n    return a + b * 2 // " + FACE + "\r\n}\r\n"
                 "\r\ntest \"t\" { assert_equal(add(1, 2), 5) }\r\n")
        invalid = "module m\nfn f() -> i32 {\n    return 1 @ 'xy'\n}\n"
        def outcome(source):
            results = []
            for lossless in (True, False):
                parser = Parser(source, file="m.crk", _lossless=lossless)
                try: tree = json.dumps(parser.program().dump(), sort_keys=True, default=repr)
                except Fault as fault: tree = ("fault", fault.diagnostic.issue())
                results.append((tree, [d.issue() for d in parser.diagnostics], parser.tokens, list(parser.token_symbols)))
            return results
        for source in (valid, invalid):
            with mock.patch.object(frontend, "_SCAN_CHARS", len(source) + 1):
                expected = outcome(source)
            self.assertEqual(expected[0], expected[1])
            self.assertEqual(outcome(source), expected)
            for chars in (1, 6, 33):
                with mock.patch.object(frontend, "_SCAN_CHARS", chars):
                    self.assertEqual(outcome(source), expected, chars)
        self.assertNotIn("fault", outcome(valid)[0][0])


if __name__ == "__main__":
    unittest.main()

"""Symbol interning in the frontend leaves tokens, trees and artifacts unchanged."""
import ast
import inspect
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend import key_policies
from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Diagnostic, Fault, NO_SYMBOL, Parser, Token, lex, new_symbol_table

ROOT = Path(__file__).resolve().parents[1]


def legacy_lex(source):
    """The lexer before interning: one fresh string per token, no symbols."""
    tokens, diagnostics = [], []
    line, col = 1, 1
    for m in frontend._PATTERN.finditer(source):
        t = Token(m.lastgroup, m.group(), m.start(), m.end(), line, col)
        tokens.append(t)
        if t.kind == "bad": diagnostics.append(frontend._unexpected(t))
        if t.kind == "nl": line, col = line + 1, 1
        else: col += len(t.text)
    tokens.append(Token("eof", "<eof>", len(source), len(source), line, col))
    return tokens, diagnostics


class LegacyParser(Parser):
    """The parser before interning: every match compares token text."""
    def __init__(self, source):
        self.lossless, self.diagnostics = legacy_lex(source)
        self._named_types = {}  # typ() shares bare types within one parser, independently of symbol interning.
        self.tokens = [t for t in self.lossless if t.kind not in ("space", "comment", "nl")]
        self.source = source
        self.pos = 0
        self.caught = []
        self.labels = []
        self.internal = False
        self.internal_name = frontend.internal_name_token(source, self.tokens)
    def take(self):
        t = self.t
        if t.kind != "eof": self.pos += 1
        return t
    def accept(self, text):
        if self.t.text == text: return self.take()
        return None
    def expect(self, text):
        if self.t.text != text: raise Fault("E002", f"Expected {text!r}, found {self.t.text!r}", self.t)
        return self.take()


def legacy_parse_module(path, source, *, _identity_sink=None):
    """modules._parse_module before interning: one reserved-name test per token."""
    import re
    parser = LegacyParser(source)
    for token in parser.lossless:
        token.file = str(path)
    try:
        program = parser.program()
    except RecursionError:
        raise Fault("E003", "Source nesting exceeds the frontend limit", parser.t)
    if parser.diagnostics:
        d = parser.diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint, notes=d.notes)
    for token in parser.lossless:
        if token.kind == "id" and re.match(r"m\d+__", token.text):
            raise Fault("E207", f"Identifier {token.text} is reserved for compiler-generated names", token)
    if _identity_sink is not None:
        _identity_sink(program, parser.lossless)
    return program


def legacy_frontend():
    return patch.object(modules, "_parse_module", legacy_parse_module)


def corpus():
    paths = sorted(path for folder in ("applications", "benchmarks", "core", "examples", "selfhost", "tests")
                   for path in (ROOT / folder).rglob("*.crk"))
    if len(paths) < 300:
        raise AssertionError("expected the .crk corpus")
    return paths


ADVERSARIAL = (
    "", "fn", 'fn main() { print("fn") print("}") }', "fn main() -> i32 { return 1 +* 2 }",
    'fn f() { let s = "unterminated }', "fn f() { let a = 1 @ 2 }", "fn f( { } fn g() { }",
    "type T { private x: i32 } enum E { A, B }", "fn f() { let fn = 1 }", "fn f() { x.. }",
    "fn f() { if a { } else if b { } else { } while c { break } for i in 0..3 { continue } }",
    "export fn f(comptime T: Type, v: T) -> Error!T { return try g(mut v) catch 0 }",
    "fn f() { let x = [3]i32{1, 2, 3} let y = x[0..2] let z = y as u8 }",
    "fn f() { let r = P{x: 1, x: 2} }", "fn f() { let P{a: b, c: _} = p }",
    "fn\tf()\r\n{ return } // trailing", "1 2 3", "}}}", "module a.b import c.{d, e}",
    "fn f() { a <<= 1 }", "fn f() { a >>= b <= c >= d != e == f }", "fn m1__x() { }",
    "keypolicy K for T { }", 'extern "C" fn c_add(a: i32, b: i32) -> i32',
    "fn f() { unsafe { g() } defer h() }", "test \"name\" { assert(true) }",
    "context C { a: mut Allocator } fn f() using C { }", "fn f(" + "(" * 40 + "1" + ")" * 40 + ") { }",
)


def token_states(tokens):
    return [dict(vars(token)) for token in tokens]


def diagnostic_states(diagnostics):
    return [(d.code, d.message, dict(vars(d.token)), d.hint) for d in diagnostics]


def parse_outcome(parser_type, source):
    parser = parser_type(source)
    try:
        tree = json.dumps(parser.program().dump(), sort_keys=True)
    except Fault as fault:
        tree = ("fault", diagnostic_states([fault.diagnostic]))
    except RecursionError:
        tree = "recursion"
    return tree, diagnostic_states(parser.diagnostics), parser.pos, token_states(parser.tokens)


class LexerParityTests(unittest.TestCase):
    def test_corpus_and_adversarial_tokens_match_the_legacy_lexer(self):
        sources = [(str(path.relative_to(ROOT)), path.read_text()) for path in corpus()]
        sources += [(repr(text), text) for text in ADVERSARIAL]
        sources.append(("non-ascii", "fn f() { let " + chr(0xE9) + " = " + chr(0x1F600) + " }"))
        for label, source in sources:
            with self.subTest(source=label):
                tokens, diagnostics = lex(source)
                expected_tokens, expected_diagnostics = legacy_lex(source)
                self.assertEqual(token_states(tokens), token_states(expected_tokens))
                self.assertEqual(diagnostic_states(diagnostics), diagnostic_states(expected_diagnostics))
                self.assertEqual("".join(token.text for token in tokens[:-1]), source)

    def test_lone_surrogates_still_lex_as_bad_characters(self):
        source = "fn f() { " + chr(0xD800) + " }"
        tokens, diagnostics = lex(source)
        self.assertEqual(token_states(tokens), token_states(legacy_lex(source)[0]))
        self.assertEqual([d.code for d in diagnostics], ["E001"])


class SymbolTableTests(unittest.TestCase):
    def test_fixed_spellings_have_the_same_id_in_every_table(self):
        self.assertEqual(len(set(frontend._FIXED_SPELLINGS)), len(frontend._FIXED_SPELLINGS))
        first, second = new_symbol_table(), new_symbol_table()
        self.assertIsNot(first, second)
        for expected, text in enumerate(frontend._FIXED_SPELLINGS):
            with self.subTest(text=text):
                self.assertEqual(frontend._FIXED_SYMBOLS[text], expected)
                self.assertEqual((first.find(text), second.find(text)), (expected, expected))
                tokens, diagnostics = legacy_lex(text)
                self.assertEqual([t.kind for t in tokens][1:], ["eof"])
                self.assertIn(tokens[0].kind, ("id", "op"))
                self.assertEqual(diagnostics, [])
        first.intern("only_here")
        self.assertIsNone(second.find("only_here"))
        self.assertIsNone(frontend._BASE_SYMBOLS.find("only_here"))

    def test_every_operator_and_matched_keyword_is_fixed(self):
        for text in Parser.PRECEDENCE:
            self.assertIn(text, frontend._FIXED_SYMBOLS)
        matched = set()
        for module in (frontend, key_policies):
            for call in ast.walk(ast.parse(inspect.getsource(module))):
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and call.func.attr in ("accept", "expect") and len(call.args) == 1
                        and isinstance(call.args[0], ast.Constant)):
                    matched.add(call.args[0].value)
        # Statement keywords are matched by comparing the current spelling.
        self.assertGreater(len(matched), 20)
        self.assertEqual(matched - set(frontend._FIXED_SYMBOLS), set())
        operators = [text for text in frontend._FIXED_SPELLINGS if not text[0].isalpha()]
        every_op = set(token.text for token in legacy_lex(
            "-> == != <= >= += -= *= /= %= &= |= ^= <<= >>= << >> .. { } ( ) [ ] , : ; . + = * / % < > ! & | ^ ~ -")[0]
            if token.kind == "op")
        self.assertEqual(set(operators), every_op)

    def test_side_table_names_each_significant_token(self):
        for path in (ROOT / "examples" / "compiler-workload" / "lexer.crk", ROOT / "core" / "map.crk",
                     ROOT / "examples" / "generic-data.crk"):
            with self.subTest(path=path.name):
                parser = Parser(path.read_text())
                significant = [t for t in parser.lossless if t.kind not in ("space", "comment", "nl")]
                self.assertEqual(len(parser.tokens), len(significant))
                self.assertTrue(all(a is b for a, b in zip(parser.tokens, significant)))
                self.assertEqual(len(parser.token_symbols), len(parser.tokens))
                self.assertEqual(parser.token_symbols.typecode, "I")
                canonical = {}
                for token, symbol in zip(parser.tokens, parser.token_symbols):
                    if token.kind in ("id", "op"):
                        self.assertEqual(parser.symbols.text(symbol), token.text)
                        self.assertIs(parser.symbols.text(symbol), token.text)
                        self.assertIs(canonical.setdefault(token.text, token.text), token.text)
                    else:
                        self.assertEqual(symbol, NO_SYMBOL)
                interned = set(parser.symbols.texts)
                self.assertEqual(interned, set(frontend._FIXED_SPELLINGS) | {
                    t.text for t in parser.lossless if t.kind in ("id", "op")})

    def test_literals_comments_and_bad_characters_are_not_interned(self):
        parser = Parser('fn f() { let a = "fn" // let\n let b = 12e3 $ }')
        self.assertEqual(len(parser.symbols), len(frontend._FIXED_SPELLINGS) + 3)   # f, a, b
        kinds = {token.kind: symbol for token, symbol in zip(parser.tokens, parser.token_symbols)}
        self.assertEqual((kinds["string"], kinds["number"], kinds["bad"], kinds["eof"]),
                         (NO_SYMBOL,) * 4)

    def test_a_string_spelled_like_a_keyword_never_matches_it(self):
        parser = Parser('"fn" fn 1')
        self.assertIsNone(parser.accept("fn"))
        self.assertIsNone(parser.accept('fn"'))
        self.assertEqual(parser.accept('"fn"').kind, "string")      # unfixed text falls back
        self.assertEqual(parser.accept("fn").kind, "id")
        with self.assertRaises(Fault) as raised:
            parser.expect("fn")
        self.assertEqual(raised.exception.diagnostic.message, "Expected 'fn', found '1'")
        self.assertEqual(parser.accept("1").kind, "number")
        self.assertIsNone(parser.accept("<eof>") and None)
        self.assertEqual(parser.t.kind, "eof")

    def test_shared_tables_must_extend_the_fixed_spellings(self):
        from crank_lang.frontend.compiler_data import Interner
        shared = new_symbol_table()
        first, second = Parser("fn alpha() { }", symbols=shared), Parser("fn beta() { alpha() }", symbols=shared)
        self.assertIs(first.symbols, second.symbols)
        alpha = shared.find("alpha")
        self.assertEqual(first.token_symbols[1], alpha)
        self.assertIn(alpha, list(second.token_symbols))
        foreign = Interner()
        foreign.intern("fn")
        for bad in (foreign, Interner(), {}, "symbols"):
            with self.subTest(bad=type(bad).__name__), self.assertRaises(ValueError):
                Parser("fn f() { }", symbols=bad)


class ParserParityTests(unittest.TestCase):
    def test_corpus_and_adversarial_trees_match_the_legacy_parser(self):
        sources = [(str(path.relative_to(ROOT)), path.read_text()) for path in corpus()]
        sources += [(repr(text), text) for text in ADVERSARIAL]
        faults = 0
        for label, source in sources:
            with self.subTest(source=label):
                actual = parse_outcome(Parser, source)
                self.assertEqual(actual, parse_outcome(LegacyParser, source))
                faults += bool(actual[1]) or isinstance(actual[0], tuple)
        self.assertGreater(faults, 10)       # rejection paths are exercised too

    def test_module_parsing_matches_the_legacy_path_on_the_corpus(self):
        def outcome(parse_module, path, source, *, capture=True):
            seen = []
            def sink(program, tokens):
                seen.append(token_states(tokens))
            try:
                tree = json.dumps(parse_module(path, source, _identity_sink=sink if capture else None).dump(), sort_keys=True)
            except Fault as fault:
                tree = diagnostic_states([fault.diagnostic])
            return tree, seen
        accepted = 0
        for path in corpus():
            with self.subTest(path=str(path.relative_to(ROOT))):
                source = path.read_text()
                actual = outcome(modules._parse_module, path, source)
                self.assertEqual(actual, outcome(legacy_parse_module, path, source))
                self.assertEqual(outcome(modules._parse_module, path, source, capture=False), (actual[0], []))
                if actual[1]:
                    accepted += 1
                    self.assertTrue(all(token["file"] == str(path) for token in actual[1][0]))
        self.assertGreater(accepted, 250)

    def test_ordinary_module_load_skips_trivia_allocations(self):
        source = "// declaration\r\n  fn f() { } // trailing comment\n"
        with patch.object(frontend, "Token", wraps=Token) as token:
            modules._parse_module(Path("unit.crk"), source)
        self.assertEqual([call.args[0] for call in token.call_args_list],
                         ["id", "id", "op", "op", "op", "op", "eof"])

    def test_the_parser_lexes_once_through_the_public_entry_point(self):
        from unittest.mock import Mock
        spy = Mock(wraps=frontend.lex)
        with patch.object(frontend, "lex", spy):
            parser = Parser("fn f() { }", file="unit.crk")
            parser.program()
        self.assertEqual(spy.call_count, 1)
        tokens, diagnostics = lex("fn f() { }", file="unit.crk")
        self.assertEqual(token_states(parser.lossless), token_states(tokens))
        self.assertEqual(diagnostics, [])
        table = new_symbol_table()
        lex("fn shared() { }", symbols=table)
        self.assertEqual(table.find("shared"), frontend.FIXED_SYMBOL_COUNT)

    def test_file_names_are_stamped_while_lexing(self):
        parser = Parser("fn f() { $ }", file="dir/unit.crk")
        self.assertEqual({token.file for token in parser.lossless}, {"dir/unit.crk"})
        self.assertEqual(parser.lossless[-1].kind, "eof")
        self.assertEqual([d.token.file for d in parser.diagnostics], ["dir/unit.crk"])
        self.assertEqual({token.file for token in Parser("fn f() { }").lossless}, {""})
        self.assertEqual({token.file for token in lex("fn f() { }")[0]}, {""})
        for bad in (None, Path("unit.crk"), 1):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                Parser("", file=bad)

    def test_reserved_identifiers_are_reported_at_their_first_token(self):
        def outcome(source, parse_module):
            try:
                return json.dumps(parse_module("m.crk", source).dump(), sort_keys=True)
            except Fault as fault:
                return diagnostic_states([fault.diagnostic])
        current, legacy = modules._parse_module, legacy_parse_module
        cases = (
            "fn ok() { }\nfn m12__late() { }\nfn m3__later() { m12__late() }",
            "fn f() { let m0__ = 1 }", "fn f() { let xm1__y = 1 }", "fn f() { let m__y = 1 }",
            'fn f() { print("m1__text") } // m2__comment', "fn f() { let m1 = 1 let __ = m1 }",
            "fn m9__a() { } fn f( { }",
        )
        for source in cases:
            with self.subTest(source=source):
                self.assertEqual(outcome(source, current), outcome(source, legacy))
        first = outcome(cases[0], current)
        self.assertEqual((first[0][0], first[0][2]["text"], first[0][2]["line"]), ("E207", "m12__late", 2))
        self.assertEqual(outcome(cases[1], current)[0][0], "E207")
        for accepted in cases[2:6]:
            self.assertIsInstance(outcome(accepted, current), str)


class ArtifactParityTests(unittest.TestCase):
    SAMPLE = ("examples/compiler-workload/main.crk", "examples/generic-data.crk",
              "examples/config-arena-report.crk", "examples/expression-evaluator.crk",
              "examples/direct-aggregates.crk", "examples/enums.crk")

    @staticmethod
    def artifacts(path):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.ir.ir import lower

        def checked():
            program, checker, diagnostics, sources = modules.compile_path(path)
            if diagnostics:
                raise AssertionError(diagnostics[0].message)
            return program, checker
        program, checker = checked()
        result = {"ast": json.dumps(program.dump(), sort_keys=True)}
        result["ir"] = json.dumps(lower(checker).dump(), sort_keys=True)
        source, manifest = CBackend(checked()[1]).generate()
        result["c"], result["c manifest"] = source, json.dumps(manifest, sort_keys=True, default=str)
        try:
            binary, manifest = DirectWasmBackend(checked()[1]).generate()
            result["wasm"], result["wasm manifest"] = binary, json.dumps(manifest, sort_keys=True, default=str)
        except (Fault, ValueError) as error:
            result["wasm"] = (type(error).__name__, str(error))
        return result

    def test_sample_programs_emit_identical_artifacts(self):
        direct = 0
        for name in self.SAMPLE:
            with self.subTest(program=name):
                actual = self.artifacts(ROOT / name)
                with legacy_frontend():
                    expected = self.artifacts(ROOT / name)
                self.assertEqual(sorted(actual), sorted(expected))
                for kind in actual:
                    self.assertEqual(actual[kind], expected[kind], kind)
                direct += isinstance(actual["wasm"], bytes)
        self.assertGreaterEqual(direct, 2)

    def test_rejected_programs_render_identical_diagnostics(self):
        def rendered(path):
            from crank_lang.ir.ir import lower
            try:
                _, checker, diagnostics, _ = modules.compile_path(path)
                if not diagnostics:
                    lower(checker)
            except Fault as fault:
                diagnostics = [fault.diagnostic]
            return [d.render(path.read_text(), str(path)) for d in diagnostics]
        paths = [*sorted((ROOT / "examples" / "invalid").glob("*.crk")),
                 *sorted((ROOT / "tests" / "reject").rglob("main.crk")),
                 *sorted((ROOT / "tests" / "reject").glob("*.crk"))]
        self.assertGreater(len(paths), 150)
        for path in paths:
            with self.subTest(path=path.name):
                actual = rendered(path)
                with legacy_frontend():
                    expected = rendered(path)
                self.assertEqual(actual, expected)
                self.assertTrue(actual)


if __name__ == "__main__":
    unittest.main()

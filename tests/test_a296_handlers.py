"""The text functions of error enums are declared and dropped by one exact search each."""
import unittest
from unittest.mock import patch

from crank_lang.frontend import error_handlers
from crank_lang.frontend.error_handlers import _values_found, add_text_functions, drop_unused_text, nodes_of, text_function
from crank_lang.frontend.frontend import Node, Parser, Token, Ty, compile_source

SOURCE = """
error First { A = "first a", B }
error Second { C = "second c" }

fn fails(n: i32) -> First!i32 {
    if n < 0 { fail First.A }
    return n
}

fn shown(n: i32) -> str {
    let value = fails(n) catch |why| { return TEXT(why) }
    if value > 0 { return "positive" }
    return "zero"
}

fn other() -> str { return OTHER }
"""


def source_of(text="error_message", other='"plain"'):
    return SOURCE.replace("TEXT", text).replace("OTHER", other)


def parse(source):
    return Parser(source).program()


def program_of(text="error_message", other='"plain"'):
    return parse(source_of(text, other))


def enum_named(program, shown):
    return next(n.value for n in program.children if n.attrs.get("error_enum") and error_handlers.shown_name(n) == shown)


def check(source):
    """The checker and the diagnostics of a source."""
    _, _, checker, diagnostics = compile_source(source)
    return checker, diagnostics


def reference_names(program):
    """What the search replaced: every name and member below the program."""
    return {n.value for n in nodes_of(program.children) if n.kind in {"name", "member"}}


class Walk(unittest.TestCase):
    def setUp(self):
        self.token = Token("identifier", "x", 0, 1, 1, 1)

    def node(self, kind, value=None, children=(), **attrs):
        return Node(kind, self.token, value, list(children), attrs)

    def test_finds_what_nodes_of_reaches(self):
        root = self.node("fn", "f", [self.node("name", "child")], resolved=Ty("i32"), count=3,
                         body=[self.node("name", "in_list")], fields={"k": (self.node("member", "in_tuple"),)},
                         single=self.node("name", "in_attr", [self.node("literal", "not_a_name")]))
        wanted = ["child", "in_list", "in_tuple", "in_attr", "not_a_name", "absent", "f"]
        reached = {n.value for n in nodes_of([root]) if n.kind in {"name", "member"}}
        self.assertEqual(_values_found([root], frozenset({"name", "member"}), wanted), reached & set(wanted))
        self.assertEqual(_values_found([root], frozenset({"name"}), wanted), {"child", "in_list", "in_attr"})
        self.assertEqual(_values_found([root], frozenset({"name"}), []), set())

    def test_stops_at_the_last_wanted_value(self):
        class Counted(list):
            read = 0
            def __iter__(self):
                type(self).read += 1
                return super().__iter__()
        holder = Node("fn", self.token, "f", Counted([self.node("name", "late")]))
        # The walk is last in, first out: the second root is searched first.
        self.assertEqual(_values_found([holder, self.node("name", "early")], frozenset({"name"}), ["early"]), {"early"})
        self.assertEqual(Counted.read, 0)
        self.assertEqual(_values_found([holder], frozenset({"name"}), ["early", "late"]), {"late"})
        self.assertEqual(Counted.read, 1)


class TextFunctions(unittest.TestCase):
    def declared(self, program):
        return [n.value for n in program.children if n.attrs.get("error_text")]

    def test_declares_each_named_text_for_each_enum_in_order(self):
        for text in ("error_message", "error_name"):
            program = program_of(text)
            self.assertEqual(reference_names(program) & {"error_message", "error_name"}, {text})
            before = list(program.children)
            add_text_functions(program)
            self.assertEqual(program.children[:len(before)], before)
            self.assertEqual(self.declared(program), [text_function(text, "First"), text_function(text, "Second")])
        program = program_of("error_name", "error_message(First.A)")
        add_text_functions(program)
        self.assertEqual(self.declared(program), [text_function(text, enum) for enum in ("First", "Second")
                                                  for text in ("error_message", "error_name")])

    def test_matches_the_whole_program_scan(self):
        for text in ("error_message", "error_name"):
            program, reference = program_of(text), program_of(text)
            add_text_functions(program)
            used = [word for word in error_handlers.TEXT_INTRINSICS if word in reference_names(reference)]
            expected = [text_function(word, enum.value) for enum in reference.children if enum.attrs.get("error_enum") for word in used]
            self.assertEqual(self.declared(program), expected)

    def test_no_search_without_an_enum_or_when_all_are_declared(self):
        plain = parse('fn error_name_of(n: i32) -> i32 { return n }\n')
        program = program_of()
        add_text_functions(program)
        size = len(program.children)
        with patch.object(error_handlers, "_values_found", wraps=_values_found) as search:
            add_text_functions(plain)
            self.assertEqual(search.call_args.args[2], [])
            add_text_functions(program)
            self.assertEqual(search.call_args.args[2], ["error_name"])
        self.assertEqual(len(program.children), size)
        self.assertEqual(self.declared(plain), [])

    def test_does_not_use_the_generator_walk(self):
        roots = []
        def recorded(root):
            roots.append(root)
            return nodes_of(root)
        with patch.object(error_handlers, "nodes_of", recorded):
            checker, diagnostics = check(source_of())
        self.assertEqual(diagnostics, [])
        self.assertEqual(self.declared(checker.program), [text_function("error_message", enum_named(checker.program, "First"))])
        self.assertTrue(roots)  # the handler of the catch is still searched for its binding
        declarations = {id(n) for n in checker.program.children}
        for root in roots:
            self.assertIsNot(root, checker.program.children)
            self.assertFalse(isinstance(root, list) and any(id(n) in declarations for n in root))

    def test_check_keeps_only_called_text_functions(self):
        for text in ("error_message", "error_name"):
            checker, diagnostics = check(source_of(text))
            self.assertEqual(diagnostics, [])
            first, second = (text_function(text, enum_named(checker.program, shown)) for shown in ("First", "Second"))
            kept = self.declared(checker.program)
            self.assertEqual(kept, [first])
            self.assertIn(first, checker.functions)
            self.assertNotIn(second, checker.functions)
            names = {n.value for n in nodes_of([n for n in checker.program.children if not n.attrs.get("error_text")]) if n.kind == "name"}
            self.assertEqual([name for name in (first, second) if name in names], kept)

    def test_drop_is_idempotent_and_keeps_order(self):
        checker, diagnostics = check(source_of("error_name", "error_message(First.B)"))
        self.assertEqual(diagnostics, [])
        kept = self.declared(checker.program)
        first = enum_named(checker.program, "First")
        self.assertEqual(kept, [text_function("error_message", first), text_function("error_name", first)])
        drop_unused_text(checker)
        self.assertEqual(self.declared(checker.program), kept)

    def test_wrong_argument_keeps_its_diagnostic_and_span(self):
        _, diagnostics = check('error E { A }\nfn f(n: i32) -> str {\n    return error_name(n)\n}\n')
        self.assertEqual([(d.code, d.token.line, d.token.col, d.token.text) for d in diagnostics], [("E103", 3, 23, "n")])


if __name__ == "__main__":
    unittest.main()

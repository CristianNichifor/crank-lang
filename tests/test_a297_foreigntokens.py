"""The C build's scan for foreign declarations and token files (backend._foreign_scan).

With loaded source text the token files are never read, so the scan skips them and
stops at the first foreign declaration. Answers, errors and files must not change.
"""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from crank_lang.backends.c.backend import _foreign_scan, build
from crank_lang.frontend.frontend import Node, Token, expression_children
from crank_lang.frontend.modules import compile_path

OPT_IN = "C imports require an explicit native opt-in: --foreign-object, or --link-library (c for libc)"
PLAIN = ('type Point { x: i32, y: i32 }\n'
         'fn pick(flag: bool) -> i32 {\n'
         '    let outer = Point { x: 1, y: 2 }\n'
         '    if flag { let inner = Point { x: outer.y, y: 3 }\n        return inner.x } else { return outer.x }\n'
         '}\n'
         'export fn main() -> i32 { return pick(true) }\n')
EXTERN = 'extern "C" fn foreign_value(x: i32) -> i32;\nexport fn main() -> i32 { unsafe { return foreign_value(1) } }\n'


def reference(program, foreign):
    """The scan as build() wrote it before: every node, both answers."""
    pending = list(getattr(program, "children", ())) + list(getattr(program, "functions", {}).values())
    token_paths = set()
    while pending:
        node = pending.pop()
        if node.token.file:
            token_paths.add(str(node.token.file))
        foreign |= bool(node.attrs.get("foreign"))
        pending.extend(expression_children(node))
        pending.extend(node.attrs.get("body", ()))
        pending.extend(node.attrs.get("else", ()))
    return foreign, token_paths


def node(kind, file="a.crk", children=(), **attrs):
    return Node(kind, Token("id", kind, 0, 1, 1, 1, file), kind, list(children), attrs)


def extern(file="c.crk"):
    return node("fn", file, foreign=True, foreign_abi="C", c_symbol="f")


class ScanTest(unittest.TestCase):
    def agree(self, program):
        for foreign in (False, True):
            expected, paths = reference(program, foreign)
            self.assertEqual(_foreign_scan(program, foreign, True), (expected, paths))
            self.assertEqual(_foreign_scan(program, foreign, False), (expected, set()))
        return reference(program, False)

    def test_empty_programs(self):
        for program in (SimpleNamespace(), SimpleNamespace(children=[]), SimpleNamespace(functions={}),
                        SimpleNamespace(children=(), functions={})):
            self.assertEqual(self.agree(program), (False, set()))

    def test_plain_tree_has_no_foreign_and_lists_every_file(self):
        program = SimpleNamespace(children=[node("fn", "a.crk", body=[node("let", "b.crk", [node("int", "")])])])
        self.assertEqual(self.agree(program), (False, {"a.crk", "b.crk"}))

    def test_foreign_declaration_under_nested_bindings(self):
        for depth in (0, 1, 7):
            inner = extern()
            for level in range(depth):
                inner = node("let", f"l{level}.crk", [node("block", body=[inner])])
            for key in ("body", "else"):
                tree = node("if", "a.crk", [node("bool")], **{key: [node("let", children=[node("int")]), inner]})
                self.assertTrue(self.agree(SimpleNamespace(children=[node("fn", body=[tree])]))[0])

    def test_foreign_declaration_in_aggregate_fields(self):
        record = node("record", fields={"x": node("int"), "y": node("record", fields={"z": extern()})})
        self.assertTrue(self.agree(SimpleNamespace(children=[node("fn", body=[node("let", children=[record])])]))[0])
        call = node("call", children=[node("name"), node("int")], fields={"only": extern()})
        self.assertTrue(self.agree(SimpleNamespace(children=[call]))[0])
        self.assertFalse(self.agree(SimpleNamespace(children=[node("record", fields={})]))[0])
        self.assertFalse(self.agree(SimpleNamespace(children=[node("record", fields={"x": node("int")})]))[0])

    def test_operands_the_walk_skips_stay_skipped(self):
        # A callee and a type operand are not runtime operands: neither scan reads them.
        callee = node("call", children=[extern(), node("int")])
        typed = node("call", children=[node("name"), extern(), node("int")])
        typed.children[0].value = "buffer"
        for call in (callee, typed):
            self.assertEqual(self.agree(SimpleNamespace(children=[call])), (False, {"a.crk"}))

    def test_ir_functions_are_scanned(self):
        program = SimpleNamespace(children=[node("fn")], functions={"f": node("fn", body=[extern()])})
        self.assertEqual(self.agree(program), (True, {"a.crk", "c.crk"}))

    def test_foreign_answer_stops_the_walk_only_without_paths(self):
        after = node("fn", "late.crk")
        program = SimpleNamespace(children=[after, extern()])  # the scan pops from the end
        self.assertEqual(_foreign_scan(program, False, True), (True, {"c.crk", "late.crk"}))
        self.assertEqual(_foreign_scan(program, False, False), (True, set()))
        del after.attrs  # reading it would raise
        self.assertEqual(_foreign_scan(program, False, False), (True, set()))
        self.assertEqual(_foreign_scan(program, True, False), (True, set()))
        with self.assertRaises(AttributeError):
            _foreign_scan(program, True, True)

    def test_checked_programs_agree(self):
        with tempfile.TemporaryDirectory() as folder:
            for text, foreign in ((PLAIN, False), (EXTERN, True)):
                path = Path(folder) / "main.crk"
                path.write_text(text)
                _, checker, diagnostics, _ = compile_path(path)
                self.assertEqual(diagnostics, [])
                answer, paths = self.agree(checker.program)
                self.assertEqual(answer, foreign)
                self.assertIn(str(path.resolve()), {str(Path(name).resolve()) for name in paths})


class BuildTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def checked(self, text, newline="\n"):
        path = self.root / "main.crk"
        path.write_bytes(text.replace("\n", newline).encode())
        _, checker, diagnostics, sources = compile_path(path)
        self.assertEqual(diagnostics, [])
        return path, checker, sources

    def emitted(self, text, name, **options):
        _, checker, sources = self.checked(text)
        if "source_inputs" in options and options["source_inputs"] is Ellipsis:
            options["source_inputs"] = sources
        output = self.root / name
        build(checker, output, target="native", emit="c", **options)
        return {item.name: item.read_text().replace(name, "OUT") for item in output.iterdir()}

    def test_empty_inputs_fall_back_to_token_files(self):
        for text in (PLAIN, EXTERN):
            given = self.emitted(text, "out-given", source_inputs=...)
            default = self.emitted(text, "out-default")  # the checker's own loaded sources
            empty = self.emitted(text, "out-empty", source_inputs={})  # token files
            self.assertEqual(given, default)
            self.assertEqual(given, empty)  # one file: both lists name it
            self.assertIn(str(self.root / "main.crk"), given["module.d"])

    def test_empty_inputs_without_loaded_sources(self):
        _, checker, _ = self.checked(PLAIN)
        del checker.source_inputs
        build(checker, self.root / "bare", target="native", emit="c")
        self.assertIn(str(self.root / "main.crk"), (self.root / "bare/module.d").read_text())
        _, checker, _ = self.checked(PLAIN)
        checker.source_inputs = {}
        build(checker, self.root / "none", target="native", emit="c")
        self.assertIn(str(self.root / "main.crk"), (self.root / "none/module.d").read_text())

    def test_opt_in_error_is_unchanged(self):
        for inputs in ("given", {}, None):
            path, checker, sources = self.checked(EXTERN)
            with self.assertRaises(ValueError) as raised:
                build(checker, self.root / "out", target="native",
                      source_inputs=sources if inputs == "given" else inputs)
            self.assertEqual(str(raised.exception), OPT_IN)
            self.assertFalse((self.root / "out").exists())

    def test_target_error_is_unchanged(self):
        for inputs in ("given", {}):
            _, checker, sources = self.checked(EXTERN)
            with self.assertRaises(Exception) as raised:
                build(checker, self.root / "out", target="wasm", source_inputs=sources if inputs == "given" else inputs)
            if inputs == "given": first = (type(raised.exception), str(raised.exception))
            self.assertEqual((type(raised.exception), str(raised.exception)), first)

    def test_changed_source_is_still_refused(self):
        # Bytes that differ from the loaded text give the file a byte digest to hold it to.
        path, checker, sources = self.checked(EXTERN, "\r\n")
        self.assertTrue(checker.source_byte_digests)
        changed = {name: text + "\n" for name, text in sources.items()}
        with self.assertRaises(ValueError) as raised:
            build(checker, self.root / "out", target="native", emit="c", source_inputs=changed)
        self.assertEqual(str(raised.exception), f"Source changed during build: {next(iter(sources))}")
        self.assertFalse((self.root / "out").exists())


if __name__ == "__main__":
    unittest.main()

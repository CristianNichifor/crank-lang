"""One-field records compared with two tagged specializations in the real checker."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.frontend.frontend import Fault, Ty, compile_source
from crank_lang.frontend.lockfile import lock_command
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/type_checker"
TRIAL = ROOT / "tests/pass/checker-tagged-ids.crk"


class TaggedIdTests(unittest.TestCase):
    def test_native_and_wasm_layout_matches_the_existing_checker(self):
        checker = BackendLayouts(checked(APP / "checker/ids.crk").records)
        trial = checked(TRIAL)
        layouts = BackendLayouts(trial.records)
        instances = {record.attrs["display_name"]: Ty(name) for name, record in trial.records.items()
                     if "display_name" in record.attrs}
        for target in ("native64", "wasm32"):
            for kind in ("Expr", "Stmt"):
                with self.subTest(target=target, kind=kind):
                    plain = Ty(kind + "Id")
                    tagged = instances[f"Place({kind}Tag)"]
                    layout = layouts.layout(tagged, target)
                    self.assertEqual(layout, checker.layout(plain, target))
                    self.assertEqual((layout.size, layout.alignment, layout.offset("f_at")), (4, 4, 0))
                    self.assertEqual(layouts.layout(Ty("array", tagged, 3), target),
                                     checker.layout(Ty("array", plain, 3), target))

    def test_real_tree_accessors_and_imported_aliased_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "checker").mkdir()
            for filename in ("crank.toml", "checker/tree.crk"):
                (root / filename).write_bytes((APP / filename).read_bytes())
            source = (APP / "checker/ids.crk").read_text(encoding="utf-8")
            # Substitute only the two declarations and their Equal implementations.
            trial = TRIAL.read_text(encoding="utf-8")
            start = trial.index("pub distinct type ExprTag")
            declarations = trial[start:trial.index("const NONE", start)]
            for kind in ("Expr", "Stmt"):
                original = f"pub type {kind}Id {{ at: u32 }}"
                self.assertIn(original, source)
                source = source.replace(original, declarations if kind == "Expr" else "")
                source = source.replace(f"impl Equal for {kind}Id from fields", "")
            (root / "checker/ids.crk").write_text(source, encoding="utf-8")
            # infer.crk keeps a Buffer(ids.StmtId) and reserves it explicitly.
            (root / "checker/trial.crk").write_text('''import "checker:ids"
import "checker:tree"
import "base:mem"
pub fn token(t: ref tree.Tree, id: ids.ExprId) -> ids.TokenId { return tree.expr_token(t, id) }
pub fn run(heap: mut Allocator) -> mem.Error!u32 {
    mut matches = try buffer.reserve(ids.StmtId, mut heap, 8)
    try buffer.push(mut matches, ids.StmtId { at: 9 })
    assert(ids.NO_EXPR == ids.ExprId { at: ids.NONE })
    return matches[0].at
}
''', encoding="utf-8")
            entry = root / "main.crk"
            entry.write_text('''import "checker:trial"
fn main() {
    mut heap = system_allocator()
    print(trial.run(mut heap) catch 0)
}
''', encoding="utf-8")
            lines = []
            self.assertEqual(lock_command(root, out=lines.append), 0, lines)
            output = []
            Interpreter(checked(entry), output.append).run()
            self.assertEqual(output, ["9"])
            entry.write_text('''import "checker:ids"
import "checker:tree"
fn wrong(t: ref tree.Tree, id: ids.StmtId) -> ids.TokenId { return tree.expr_token(t, id) }
fn main() {}
''', encoding="utf-8")
            with self.assertRaises(Fault) as failed:
                checked(entry)
            self.assertEqual(failed.exception.diagnostic.code, "E103")

    def test_private_alias_in_explicit_type_position_leaves_values_alone(self):
        _, _, checker, diagnostics = compile_source('''type Box(comptime T: Type) { value: T }
type Number = Box(u32)
fn copy(comptime T: Type, x: T) -> T { return x }
fn main() {
    let Number = 7
    let x = copy(Number, Box(u32) { value: 9 })
    print(x.value, Number)
}
''')
        self.assertEqual(diagnostics, [])
        lines = []
        Interpreter(lower(checker), lines.append).run()
        self.assertEqual(lines, ["9 7"])

    def test_selected_alias_and_enum_alias_keep_the_exporters_types(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "ids.crk").write_text("""pub type Box(comptime T: Type) { value: T }
pub type Number = Box(u32)
pub enum Choice(comptime T: Type) { None, Some(T) }
pub type Answer = Choice(u32)
pub fn answer() -> Answer { return Choice(u32).Some(7) }
""", encoding="utf-8")
            entry = root / "main.crk"
            entry.write_text("""import ids.{Number, Answer, answer}
type Box(comptime T: Type) { other: T }
fn copy(comptime T: Type, x: T) -> T { return x }
fn main() {
    let n = copy(Number, Number { value: 9 })
    print(n.value, copy(Answer, answer()))
}
""", encoding="utf-8")
            lines = []
            Interpreter(checked(entry), lines.append).run()
            self.assertEqual(lines, ["9 Choice(u32).Some(7)"])

    def test_aliased_type_operand_still_validates_its_arguments(self):
        diagnostics = compile_source("""type Box(comptime T: Type) { value: T }
type Number = Box(Absent)
fn accept(comptime T: Type) {}
fn main() { accept(Number) }
""")[3]
        self.assertEqual([d.code for d in diagnostics], ["E130"])
        self.assertIn("Absent", diagnostics[0].message)

    def test_nested_aliases_mix_with_concrete_and_symbolic_types(self):
        _, _, checker, diagnostics = compile_source("""type Box(comptime D: Type) { value: D }
type Number = Box(u32)
type Count = Number
type Pair(comptime A: Type, comptime B: Type) { left: A, right: B }
fn copy(comptime T: Type, x: T) -> T { return x }
fn forward(comptime T: Type, x: T) -> T {
    let a = Pair(T, Box(Count)) { left: x, right: Box(Count) { value: Number { value: 9 } } }
    let b = copy(Pair(T, Box(Count)), a)
    let c = copy(Pair(u32, Number), Pair(u32, Number) { left: 3, right: b.right.value })
    print(c.left, c.right.value)
    return b.left
}
fn main() { print(forward(33 as i32)) }
""")
        self.assertEqual(diagnostics, [])
        lines = []
        Interpreter(lower(checker), lines.append).run()
        self.assertEqual(lines, ["3 9", "33"])

    def test_nested_qualified_alias_in_explicit_call_and_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "ids.crk").write_text("""pub type Box(comptime T: Type) { value: T }
pub type Number = Box(u32)
""", encoding="utf-8")
            entry = root / "main.crk"
            entry.write_text("""import "project:ids"
import "base:mem"
type Box(comptime T: Type) { local: T }
fn copy(comptime T: Type, x: T) -> T { return x }
fn run(heap: mut Allocator) -> mem.Error!u32 {
    mut values = try buffer.reserve(Box(ids.Number), mut heap, 2)
    let n = ids.Number { value: 19 }
    try buffer.push(mut values, copy(Box(ids.Number), Box(ids.Number) { local: n }))
    return values[0].local.value
}
fn main() {
    mut heap = system_allocator()
    print(run(mut heap) catch 0)
}
""", encoding="utf-8")
            lines = []
            Interpreter(checked(entry), lines.append).run()
            self.assertEqual(lines, ["19"])

    def test_parameter_shadows_the_alias_in_signatures_and_operands(self):
        _, _, checker, diagnostics = compile_source("""type Box(comptime D: Type) { value: D }
type Number = Box(u32)
fn copy(comptime U: Type, x: U) -> U { return x }
fn f(comptime Number: Type, x: Number) -> Number { return copy(Number, x) }
fn main() { print(f(i32, 1)) }
""")
        self.assertEqual(diagnostics, [])
        lines = []
        Interpreter(lower(checker), lines.append).run()
        self.assertEqual(lines, ["1"])

    def test_bad_operands_keep_the_expanded_diagnostic(self):
        prefix = """type Box(comptime T: Type) { value: T }
type Number = Box(u32)
type Pair(comptime A: Type, comptime B: Type) { left: A, right: B }
fn accept(comptime T: Type) {}
"""
        for operand in ("Pair(Number)", "Pair(Number, u32, i16)", "Pair(Number, 7)",
                        "Pair(Number, Missing)", "Pair(Number, Unknown.Type)", "Unknown(Number)"):
            with self.subTest(operand=operand):
                def issue(spelling):
                    source = prefix + "fn main() { accept(" + spelling + ") }"
                    first, = compile_source(source)[3]
                    return first.code, first.message, first.token.line, first.hint

                actual = issue(operand)
                self.assertEqual(actual[0], "E130")
                self.assertEqual(actual, issue(operand.replace("Number", "Box(u32)")))

    def test_nested_alias_cycles_are_still_rejected(self):
        for definitions in ("type A = Box(A)", "type A = Box(B)\ntype B = Box(A)"):
            with self.subTest(definitions=definitions):
                source = ("type Box(comptime T: Type) { value: T }\n" + definitions +
                          "\nfn accept(comptime T: Type) {}\nfn main() { accept(Box(A)) }")
                diagnostics = compile_source(source)[3]
                self.assertEqual({d.code for d in diagnostics}, {"E709"})

    def test_bad_container_arity_retains_its_diagnostic_with_an_unrelated_alias(self):
        def issue(alias):
            diagnostics = compile_source('''import "base:mem"
type Box(comptime D: Type) { value: D }
''' + alias + '''
fn reserve(heap: mut Allocator) -> mem.Error!void {
    mut values = try buffer.reserve(Buffer(u32, i16), mut heap, 2)
}
fn main() {}
''')[3]
            first, = diagnostics
            return first.code, first.message, first.token.line, first.token.col

        self.assertEqual(issue("type Number = Box(u32)"), issue(""))

    def test_nested_alias_does_not_hide_a_different_type_argument(self):
        first, = compile_source("""type Box(comptime T: Type) { value: T }
type Number = Box(u32)
fn copy(comptime T: Type, x: T) -> T { return x }
fn main() { print(copy(Box(Number), Box(i32) { value: 1 })) }
""")[3]
        self.assertEqual(first.code, "E103")
        self.assertIn("Box(Box(u32))", first.message)
        self.assertIn("Box(i32)", first.message)

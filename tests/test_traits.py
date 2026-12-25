"""Static traits: impl calls lower to direct calls before any backend runs."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter

HEAD = """trait Equal { fn equal(self: ref Self, other: ref Self) -> bool }
type Uid { raw: u32 }
impl Equal for Uid { fn equal(self: ref Uid, other: ref Uid) -> bool { return self.raw == other.raw } }
impl Equal for i32 { fn equal(self: ref i32, other: ref i32) -> bool { return self == other } }
fn same(comptime T: Type, a: ref T, b: ref T) -> bool where T: Equal { return Equal.equal(a, b) }
"""


def compile_source(source, extra=None):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        for name, text in (extra or {}).items(): (Path(folder) / name).write_text(text)
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            d = diagnostics[0]
            raise Fault(d.code, d.message, d.token, d.hint)
        return lower(checker)


def calls(node, found):
    if node.kind == "call": found.add(node.attrs.get("callee"))
    for child in node.children: calls(child, found)
    for key in ("body", "else", "arms"):
        for child in node.attrs.get(key, []): calls(child, found)
    return found


def run_main(ir):
    lines = []
    Interpreter(ir, lines.append).run()
    return lines


class StaticTraitTests(unittest.TestCase):
    def test_a_trait_named_through_its_module_lowers_like_a_selected_one(self):
        library = {"lib.crk": "pub trait Area { fn area(self: ref Self) -> i32 }\n"}
        built = []
        for imported, name in (("import lib.{Area}", "Area"), ('import "project:lib"', "lib.Area")):
            ir = compile_source(f"""{imported}
type Square {{ side: i32 }}
impl {name} for Square {{ fn area(self: ref Self) -> i32 {{ return self.side * self.side }} }}
fn total(comptime T: Type, a: ref T) -> i32 where T: {name} {{ return {name}.area(a) + 1 }}
fn main() {{ print(total(Square, Square {{ side: 3 }})) }}
""", library)
            self.assertEqual(run_main(ir), ["10"])
            built.append(DirectWasmBackend(ir).generate()[0])
        self.assertEqual(built[0], built[1])

    def test_calls_become_direct_calls_to_impl_functions(self):
        ir = compile_source(HEAD + """fn main() {
    let a = Uid { raw: 1 }
    let n: i32 = 4
    print(Equal.equal(a, a))
    print(same(Uid, a, a))
    print(same(i32, n, 5))
}
""")
        self.assertIn("Equal__Uid__equal", ir.functions)
        self.assertIn("Equal__i32__equal", ir.functions)
        self.assertNotIn("Equal__equal", ir.functions)
        found = set()
        for fn in ir.functions.values(): calls(fn, found)
        self.assertLessEqual({"Equal__Uid__equal", "Equal__i32__equal"}, found)
        self.assertNotIn("Equal__equal", found)
        self.assertNotIn("equal", found)
        self.assertEqual(run_main(ir), ["true", "true", "false"])

    def test_impls_work_inside_an_imported_module(self):
        library = ("module ids\n" + HEAD + "export fn equal_ids(a: u32, b: u32) -> bool {\n"
                   "    let x = Uid { raw: a }\n    let y = Uid { raw: b }\n"
                   "    return same(Uid, x, y) == Equal.equal(x, y) and Equal.equal(x, y)\n}\n")
        ir = compile_source("module main\nimport ids.{equal_ids}\nfn main() { print(equal_ids(3, 3)) }\n",
                            {"ids.crk": library})
        self.assertEqual(run_main(ir), ["true"])

    def test_generic_impl_is_specialised_per_use_and_free_when_unused(self):
        generic = HEAD + """type Wrapper(comptime T: Type) { value: T }
impl(comptime T: Type) Equal for Wrapper(T) where T: Equal {
    fn equal(self: ref Wrapper(T), other: ref Wrapper(T)) -> bool { return Equal.equal(self.value, other.value) }
}
"""
        unused = compile_source(generic + "fn main() { print(1) }\n")
        self.assertFalse([name for name in unused.functions if "Wrapper" in name or name.startswith("same")])
        used = compile_source(generic + """fn main() {
    let a = Wrapper(i32) { value: 4 }
    let b = Wrapper(Uid) { value: Uid { raw: 4 } }
    print(Equal.equal(a, a))
    print(same(Wrapper(Uid), b, b))
}
""")
        self.assertEqual(run_main(used), ["true", "true"])
        self.assertEqual(len([name for name in used.functions if name.startswith("Equal__Wrapper__equal")]), 2)
        with self.assertRaises(Fault) as raised:
            compile_source(generic + "type Raw { n: u8 }\nfn main() { let r = Wrapper(Raw) { value: Raw { n: 1 } }\n print(Equal.equal(r, r)) }\n")
        self.assertEqual(raised.exception.diagnostic.code, "E223")
        self.assertIn("Raw does not implement Equal", raised.exception.diagnostic.message)

    def test_value_method_syntax_is_rejected_with_the_qualified_form(self):
        with self.assertRaises(Fault) as raised:
            compile_source(HEAD + "fn main() { let n: i32 = 1\n print(n.equal(n)) }\n")
        self.assertEqual(raised.exception.diagnostic.code, "E228")
        self.assertIn("Equal.equal(value)", raised.exception.diagnostic.message)

    def test_diagnostics(self):
        cases = {
            "E220": "impl Missing for i32 { }\nfn main() {}\n",
            "E223": HEAD + "fn main() { let x: u8 = 1\n print(same(u8, x, x)) }\n",
            "E225": HEAD + "fn less(comptime T: Type, a: T, b: T) -> bool where T: Equal { return a < b }\nfn main() {}\n",
            "E226": HEAD + "impl Equal for Uid { fn equal(self: ref Uid, other: ref Uid) -> bool { return true } }\nfn main() {}\n",
        }
        for code, source in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(Fault) as raised: compile_source(source)
                self.assertEqual(raised.exception.diagnostic.code, code)


LIB = """module shapes
pub trait Equal { fn equal(self: ref Self, other: ref Self) -> bool }
pub type Tag { raw: u8 }
impl Equal for i32 { fn equal(self: ref i32, other: ref i32) -> bool { return self == other } }
impl Equal for Tag { fn equal(self: ref Tag, other: ref Tag) -> bool { return self.raw == other.raw } }
export fn same(comptime T: Type, a: ref T, b: ref T) -> bool where T: Equal { return Equal.equal(a, b) }
"""
MAIN = "module main\nimport shapes.{Equal,Tag,same}\ntype Uid { raw: u32 }\n"
ID_IMPL = "impl Equal for Uid { fn equal(self: ref Uid, other: ref Uid) -> bool { return self.raw == other.raw } }\n"


class CrossModuleTraitTests(unittest.TestCase):
    def fault(self, source, extra):
        with self.assertRaises(Fault) as raised: compile_source(source, extra)
        return raised.exception.diagnostic.code

    def test_imported_trait_is_implemented_and_called_across_modules(self):
        ir = compile_source(MAIN + ID_IMPL + """fn main() {
    let a = Uid { raw: 1 }
    let b = Uid { raw: 2 }
    let n: i32 = 4
    let t = Tag { raw: 7 }
    print(Equal.equal(a, b))
    print(Equal.equal(a, a))
    print(same(Uid, a, a))
    print(same(i32, n, n))
    print(Equal.equal(t, t))
}
""", {"shapes.crk": LIB})
        self.assertEqual(run_main(ir), ["false", "true", "true", "true", "true"])
        found = set()
        for fn in ir.functions.values(): calls(fn, found)
        self.assertIn("Equal__Uid__equal", found)
        self.assertFalse([name for name in ir.functions if name.endswith("Equal__equal")])

    def test_an_equality_from_fields_beside_functions_named_like_its_locals(self):
        fixture = Path(__file__).parent / "pass" / "traits-from-fields-names.crk"
        source = fixture.read_text(encoding="utf-8")
        self.assertEqual(run_main(compile_source(source)), [source.splitlines()[0].removeprefix("// expect: ")])
        imported = "import lib.{other}\ntype P { x: i32 }\nimpl Equal for P from fields\nfn main() { let a = P { x: 1 } print(a == a, other(3)) }\n"
        self.assertEqual(run_main(compile_source(imported, {"lib.crk": "export fn other(n: i32) -> i32 { return n }\n"})), ["true 3"])

    def test_an_equality_from_fields_uses_the_written_one_of_a_part(self):
        fixture = Path(__file__).parent / "pass" / "traits-from-fields-written.crk"
        source = fixture.read_text(encoding="utf-8")
        self.assertEqual(run_main(compile_source(source)), source.splitlines()[0].removeprefix("// expect: ").split(" / "))
        lib = "pub type D { v: i32 }\nimpl Equal for D { fn equal(self: ref Self, o: ref Self) -> bool { return self.v % 10 == o.v % 10 } }\n"
        imported = ("import \"project:lib\"\nenum N { A(lib.D), C }\nimpl Equal for N from fields\n"
                    "fn main() { print(N.A(lib.D { v: 1 }) == N.A(lib.D { v: 21 }), N.A(lib.D { v: 1 }) == N.A(lib.D { v: 2 }), N.C == N.C) }\n")
        self.assertEqual(run_main(compile_source(imported, {"lib.crk": lib})), ["true false true"])

    def test_traits_resolve_by_declaration_not_spelling(self):
        other = ("module other\ntrait Equal { fn equal(self: ref Self) -> i32 }\n"
                 "impl Equal for i32 { fn equal(self: ref i32) -> i32 { return 9 } }\n"
                 "export fn nine(n: i32) -> i32 { return Equal.equal(n) }\n")
        ir = compile_source("module main\nimport shapes.{Equal,same}\nimport other.{nine}\n"
                            "fn main() { let n: i32 = 4\n print(same(i32, n, n))\n print(Equal.equal(n, n))\n print(nine(n)) }\n",
                            {"shapes.crk": LIB, "other.crk": other})
        self.assertEqual(run_main(ir), ["true", "true", "9"])

    def test_qualified_call_alone_selects_only_the_named_export(self):
        library = """pub trait Score {
    fn points(self: ref Self) -> i32
    fn twice(self: ref Self) -> i32 { return Score.points(self) * 2 }
}
impl Score for i32 { fn points(self: ref Self) -> i32 { return self + 1 } }
trait Hidden { fn points(self: ref Self) -> i32 }
"""
        extra = {"one.crk": library + "impl Score for u8 { fn points(self: ref Self) -> i32 { return 7 } }\n",
                 "two.crk": library.replace("self + 1", "self + 2")}
        head = 'import "project:one" as first\nimport "project:two"\nfn main() { let n: i32 = 3\n'
        source = head + "print(first.Score.points(n), two.Score.twice(n)) }"
        self.assertEqual(run_main(compile_source(source, extra)), ["4 10"])
        for call, code in (("two.Score.points(1 as u8)", "E223"),
                           ("first.Hidden.points(n)", "E204"),
                           ("Score.points(n)", "E295")):
            with self.subTest(call=call):
                self.assertEqual(self.fault(head + f"print(first.Score.points(n), {call}) }}", extra), code)

    def test_method_needs_its_trait_in_scope(self):
        with self.assertRaises(Fault):
            compile_source("module main\nimport shapes.{Tag}\nfn main() { let t = Tag { raw: 1 }\n print(Equal.equal(t, t)) }\n",
                           {"shapes.crk": LIB})

    def test_cross_module_diagnostics(self):
        extra = {"shapes.crk": LIB}
        cases = {
            "E204": "module main\nimport shapes.{Hidden}\nfn main() {}\n",
            "E220": "module main\nimport shapes.{Tag}\ntype Uid { raw: u32 }\n"
                    "impl Same for Uid { fn same(self: ref Uid, other: ref Uid) -> bool { return true } }\nfn main() {}\n",
            "E221": MAIN + "impl Equal for Uid { fn equal(self: ref Uid, other: ref Tag) -> bool { return true } }\nfn main() {}\n",
            "E222": MAIN + "impl Equal for Uid { }\nfn main() {}\n",
            "E223": MAIN + "fn main() { let a = Uid { raw: 1 }\n print(same(Uid, a, a)) }\n",
            "E226": MAIN + ID_IMPL + ID_IMPL + "fn main() {}\n",
        }
        for code, source in cases.items():
            with self.subTest(code=code): self.assertEqual(self.fault(source, extra), code)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_cross_module_fixture_agrees_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        root = Path(__file__).resolve().parent / "pass"
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "support").mkdir()
            shutil.copy(root / "support" / "trait_shapes.crk", Path(folder) / "support")
            results = fuzz.execute((root / "traits-modules.crk").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"} & set(results))
        self.assertEqual(len(results), 4)
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(),
                         ["false", "true", "true", "false", "true", "false", "true", "93", "16", "-1", "16"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_a_trait_named_through_its_module_agrees_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        root = Path(__file__).resolve().parent / "pass/trait-qualified"
        with tempfile.TemporaryDirectory() as folder:
            shutil.copy(root / "shown.crk", folder)
            results = fuzz.execute((root / "main.crk").read_text(encoding="utf-8"), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].split(), [b"1058"])

    def test_diagnostics_show_source_names(self):
        library = LIB + "pub type Box(comptime T: Type) { value: T }\n"
        cases = [
            "module main\nimport shapes.{Equal,Tag,same}\ntype Uid { raw: u32 }\nfn main() { let a = Uid { raw: 1 }\n print(same(Uid, a, a)) }\n",
            "module main\nimport shapes.{Equal,Tag,same}\ntype Uid { raw: u32 }\nfn main() { let a = Uid { raw: 1 }\n print(Equal.equal(a, a)) }\n",
            "module main\nimport shapes.{Equal,Box,same}\nfn main() { let a = Box(u8) { value: 1 }\n print(same(Box(u8), a, a)) }\n",
            "module main\nimport shapes.{Equal,Tag}\nfn main() { let t = Tag { raw: 1 }\n print(t.equal(t)) }\n",
        ]
        wanted = ["Uid does not implement Equal", "Uid does not implement Equal", "Box(u8) does not implement Equal", "Equal.equal(value)"]
        for source, text in zip(cases, wanted):
            with self.subTest(source=source):
                with self.assertRaises(Fault) as raised: compile_source(source, {"shapes.crk": library})
                message = raised.exception.diagnostic.message
                self.assertIn(text, message)
                self.assertNotRegex(message, r"m\d+__|@data_")

    def test_orphan_impls_are_rejected(self):
        extra = {"shapes.crk": LIB}
        body = "{ fn equal(self: ref Self, other: ref Self) -> bool { return true } }\nfn main() {}\n"
        for head in ("u8", "Tag"):
            with self.subTest(head=head):
                self.assertEqual(self.fault(f"module main\nimport shapes.{{Equal,Tag}}\nimpl Equal for {head} " + body, extra), "E227")


if __name__ == "__main__":
    unittest.main()


DEFAULTS = """trait Equal {
    fn equal(self: ref Self, other: ref Self) -> bool
    fn ne(self: ref Self, other: ref Self) -> bool { return Equal.equal(self, other) == false }
}
trait Ordered: Equal { fn less(self: ref Self, other: ref Self) -> bool }
trait Default { fn make() -> Self }
trait Marker { }
type Uid { raw: u32 }
impl Equal for Uid { fn equal(self: ref Uid, other: ref Uid) -> bool { return self.raw == other.raw } }
impl Ordered for Uid { fn less(self: ref Uid, other: ref Uid) -> bool { return self.raw < other.raw } }
impl Default for Uid { fn make() -> Uid { return Uid { raw: 42 } } }
impl Marker for Uid { }
"""


class DefaultAssociatedSupertraitTests(unittest.TestCase):
    def fault(self, source, extra=None):
        with self.assertRaises(Fault) as raised: compile_source(source, extra)
        return raised.exception.diagnostic.code

    def test_inline_trait_default_constructs_unit_error_once(self):
        from crank_lang.frontend.frontend import compile_source as inline
        source = """error Bad { Empty }
trait T { fn read(self: ref Self) -> Bad!i32 { fail Bad.Empty } }
impl T for i32 {}
fn read(x: ref i32) -> Bad!i32 { return T.read(x) }
fn main() {}
"""
        self.assertEqual(inline(source)[-1], [])
        with self.assertRaises(Fault) as caught:
            inline(source.replace("Bad.Empty", "Bad.Empty()"))
        self.assertEqual(caught.exception.diagnostic.code, "E190")

    def test_default_method_is_specialised_only_where_it_is_called(self):
        unused = compile_source(DEFAULTS + "fn main() { print(1) }\n")
        self.assertFalse([name for name in unused.functions if name.startswith("Equal__ne") or name.endswith("__")])
        used = compile_source(DEFAULTS + "fn main() { let a = Uid { raw: 1 }\n print(Equal.ne(a, a)) }\n")
        self.assertEqual(run_main(used), ["false"])
        self.assertEqual(len([name for name in used.functions if name.startswith("Equal__ne")]), 1)
        found = set()
        for fn in used.functions.values(): calls(fn, found)
        self.assertIn("Equal__Uid__equal", found)
        self.assertNotIn("Equal__equal", found)

    def test_default_checks_associated_result_before_specialization(self):
        source = """trait Source {
    type Item
    fn read(self: ref Self) -> Item
    fn copy(self: ref Self) -> Item { return true }
}
fn main() {}
"""
        self.assertEqual(self.fault(source), "E103")

    def test_default_does_not_conflate_supertrait_associated_names(self):
        source = """trait Parent {
    type Item
    fn read(self: ref Self) -> Item
}
trait Child: Parent {
    type Item
    fn copy(self: ref Self) -> Item { return Parent.read(self) }
}
fn main() {}
"""
        self.assertEqual(self.fault(source), "E103")

    def test_inherited_default_cannot_supply_its_own_associated_type(self):
        source = """trait Source {
    type Item
    fn copy(self: ref Self, value: Item) -> Item { return value }
}
impl Source for i32 {}
fn main() {
    let n: i32 = 1
    print(Source.copy(n, n))
}
"""
        self.assertEqual(self.fault(source), "E221")

    def test_impl_method_overrides_the_default(self):
        ir = compile_source(DEFAULTS + "impl Equal for i32 { fn equal(self: ref i32, other: ref i32) -> bool { return self == other }\n"
                            " fn ne(self: ref i32, other: ref i32) -> bool { return true } }\n"
                            "fn main() { let n: i32 = 4\n print(Equal.ne(n, n)) }\n")
        self.assertEqual(run_main(ir), ["true"])
        self.assertIn("Equal__i32__ne", ir.functions)

    def test_associated_function_is_a_direct_call_to_the_impl(self):
        ir = compile_source(DEFAULTS + "fn fresh(comptime T: Type) -> T where T: Default { return Default.make(T) }\n"
                            "fn main() { print(Default.make(Uid).raw)\n print(fresh(Uid).raw) }\n")
        self.assertEqual(run_main(ir), ["42", "42"])
        found = set()
        for fn in ir.functions.values(): calls(fn, found)
        self.assertIn("Default__Uid__make", found)
        self.assertNotIn("Default__make", found)

    def test_derived_task_supertraits_on_concrete_and_generic_defaults(self):
        source = """import "base:task"
trait Transfer: task.Givable + task.Shareable + Equal {}
trait Deliver: Transfer { fn read(self: ref Self) -> bool { return Equal.equal(self, self) } }
type Data { value: i32 }
impl Equal for Data from fields
impl Transfer for Data {}
impl Deliver for Data {}
type Packet(comptime T: Type) { value: T }
impl(comptime T: Type) Equal for Packet(T) where T: Equal {
    fn equal(self: ref Self, other: ref Self) -> bool { return Equal.equal(self.value, other.value) }
}
impl(comptime T: Type) Transfer for Packet(T) {}
impl(comptime T: Type) Deliver for Packet(T) {}
fn read_packet(comptime T: Type, x: ref T) -> bool where T: Deliver { return Deliver.read(x) }
"""
        main = """fn main() {
    let v = Data { value: 3 }
    let p = Packet(Data) { value: v }
    print(Deliver.read(v))
    print(Deliver.read(p))
    print(read_packet(p))
}
"""
        self.assertEqual(run_main(compile_source(source + main)), ["true", "true", "true"])
        for call in ("Deliver.read(p)", "read_packet(p)"):
            with self.subTest(call=call):
                invalid = 'import "base:c"\n' + source + f"""type Handle {{ p: Ptr(u8) }}
impl Equal for Handle {{ fn equal(self: ref Self, other: ref Self) -> bool {{ return true }} }}
fn bad(p: ref Packet(Handle)) -> bool {{ return {call} }}
fn main() {{}}
"""
                self.assertEqual(self.fault(invalid), "E223")

    def test_user_trait_named_givable_still_requires_a_constructor_impl(self):
        source = """trait Givable {}
trait Transfer: Givable {}
type Packet(comptime T: Type) { value: T }
impl(comptime T: Type) Transfer for Packet(T) {}
fn main() {}
"""
        self.assertEqual(self.fault(source), "E229")

    def test_slice_argument_still_proves_the_generic_impl_bound(self):
        source = """
trait Marker {}
trait Source { fn tag(self: Self) -> i32 }
type Packet(comptime U: Type) { value: U }
impl(comptime U: Type) Source for Packet(U) where U: Marker {
    fn tag(self: Self) -> i32 { return 7 }
}
fn main() {
    let packet = Packet([]u8) { value: "hi" }
    print(Source.tag(packet))
}
"""
        with self.assertRaises(Fault) as raised:
            compile_source(source)
        self.assertEqual(raised.exception.diagnostic.code, "E223")
        self.assertIn("[]u8 does not implement Marker", raised.exception.diagnostic.message)

    def test_associated_type_fixed_only_by_a_method_parameter(self):
        traits = """pub trait Sink {
    type Item
    fn put(self: ref Self, value: Item)
}
pub trait Ready: Sink {}
"""
        source = """type Cell(comptime U: Type) { x: U }
impl(comptime U: Type) Sink for Cell(U) {
    fn put(self: ref Self, value: U) { print(value) }
}
impl(comptime U: Type) Ready for Cell(U) {}
fn send(comptime T: Type, s: ref T, x: T.Item) where T: Sink { Sink.put(s, x) }
fn forward(comptime T: Type, s: ref T, x: T.Item) where T: Ready { send(s, x) }
fn main() {
    let v = Cell(i32) { x: 2 }
    send(v, 42)
    forward(Cell(i32), v, 3)
}
"""
        for header, library in ((traits, None), ("import lib.{Sink,Ready}\n", {"lib.crk": traits})):
            with self.subTest(header=header):
                self.assertEqual(run_main(compile_source(header + source, library)), ["42", "3"])
                for bad in (source.replace("42", "true"), source.replace("v, 3", "v, false")):
                    self.assertEqual(self.fault(header + bad, library), "E103")
                self.assertEqual(self.fault(header + source.replace("T.Item", "T.Missing"), library), "E392")

    def test_explicit_associated_type_operands_across_modules(self):
        library = {"lib.crk": """pub trait Source {
    type Item
    fn read(self: ref Self) -> Item
}
pub enum Reply(comptime U: Type) { Found(U), Empty }
pub fn keep(comptime U: Type, value: U) -> U { return value }
"""}
        source = """import "project:lib"
type Cell { x: i32 }
impl lib.Source for Cell { fn read(self: ref Self) -> i32 { return self.x } }
fn lookup(comptime T: Type, c: ref T) -> lib.Reply(T.Item) where T: lib.Source {
    let value = lib.keep(T.Item, lib.Source.read(c))
    return lib.keep(lib.Reply(T.Item), lib.Reply(T.Item).Found(value))
}
fn main() {
    let c = Cell { x: 42 }
    print(lookup(c) == lib.Reply(i32).Found(42))
}
"""
        self.assertEqual(run_main(compile_source(source, library)), ["true"])
        for operand in ("keep(T.Item,", "keep(lib.Reply(T.Item),", "Reply(T.Item).Found"):
            with self.subTest(operand=operand):
                bad = source.replace(operand, operand.replace("T.Item", "T.Unknown"))
                self.assertEqual(self.fault(bad, library), "E392")
        self.assertEqual(self.fault(source.replace("keep(T.Item,", "keep(c.x,"), library), "E130")

    def test_associated_types_inside_generic_constructor_arguments(self):
        traits = """import "core:option"
pub type Pair(comptime A: Type, comptime B: Type) { a: A, b: B }
pub trait Sink {
    type Item
    fn put(self: ref Self, value: Pair(u8, option.Option(Item)))
}
pub trait Source {
    type Item
    fn get(self: ref Self) -> option.Option(Item)
}
"""
        source = """type Cell(comptime U: Type) { x: U }
impl(comptime U: Type) Sink for Cell(U) {
    fn put(self: ref Self, value: Pair(u8, option.Option(U))) { print(option.unwrap_or(value.b, self.x)) }
}
type Number { x: i32 }
impl Source for Number {
    fn get(self: ref Self) -> option.Option(i32) { return option.Option(i32).Some(self.x) }
}
fn read(comptime T: Type, c: ref T) -> option.Option(T.Item) where T: Source {
    return Source.get(c)
}
fn send(comptime T: Type, c: ref T, p: Pair(u8, option.Option(T.Item))) where T: Sink {
    Sink.put(c, p)
}
fn main() {
    let n = Number { x: 42 }
    let v = Cell(i32) { x: 2 }
    let p = Pair(u8, option.Option(i32)) { a: 1, b: read(n) }
    send(v, p)
    send(Cell(i32), v, p)
}
"""
        imported = 'import "core:option"\nimport lib.{Pair,Sink,Source}\n'
        for header, library in ((traits, None), (imported, {"lib.crk": traits})):
            with self.subTest(header=header):
                self.assertEqual(run_main(compile_source(header + source, library)), ["42", "42"])
                wrong = source.replace("Cell(i32)", "Cell(u8)")
                self.assertEqual(self.fault(header + wrong, library), "E103")
                self.assertEqual(self.fault(header + source.replace("T.Item", "T.Missing"), library), "E392")
                wrong = source.replace("value: Pair(u8,", "value: Pair(i32,")
                self.assertEqual(self.fault(header + wrong, library), "E221")

    def test_nested_associated_types_in_parameters_and_results(self):
        traits = """pub trait Sink {
    type Item
    fn put(self: ref Self, value: []Item)
}
pub trait Grid {
    type Item
    fn cells(self: ref Self) -> [2][2]Item
}
"""
        source = """type Cell(comptime U: Type) { x: U }
impl(comptime U: Type) Sink for Cell(U) {
    fn put(self: ref Self, value: []U) { print(value[0]) }
}
fn send(comptime T: Type, s: ref T, x: []T.Item) where T: Sink { Sink.put(s, x) }
type Data { x: i32 }
impl Grid for Data {
    fn cells(self: ref Self) -> [2][2]i32 {
        return [2][2]i32 { [2]i32 { 3, 5 }, [2]i32 { 7, self.x } }
    }
}
fn last(comptime T: Type, s: ref T) -> T.Item where T: Grid {
    let matrix = Grid.cells(s)
    return matrix[1][1]
}
fn main() {
    let v = Cell(i32) { x: 2 }
    let xs = [2]i32 { 4, 5 }
    send(v, view(xs))
    send(Cell(i32), v, view(xs))
    let grid = Data { x: 17 }
    print(last(grid))
    print(last(Data, grid))
}
"""
        for header, library in ((traits, None), ("import lib.{Sink,Grid}\n", {"lib.crk": traits})):
            with self.subTest(header=header):
                self.assertEqual(run_main(compile_source(header + source, library)), ["4", "4", "17", "17"])
                wrong = source.replace("[2]i32 { 4, 5 }", "[2]u8 { 4, 5 }")
                self.assertEqual(self.fault(header + wrong, library), "E103")
                self.assertEqual(self.fault(header + source.replace("T.Item", "T.Missing"), library), "E392")
        self.assertEqual(self.fault(traits.replace("[2][2]Item", "[2][3]Item") + source), "E221")

    def test_associated_function_binds_item_from_explicit_self(self):
        traits = """import "core:option"
pub trait Codec {
    type Item
    fn missing() -> option.Option(Item)
    fn convert(value: Item) -> Item
    fn optional(value: option.Option(Item)) -> option.Option(Item)
}
"""
        source = """type Cell(comptime U: Type) { x: U }
impl(comptime U: Type) Codec for Cell(U) {
    fn missing() -> option.Option(U) { return option.Option(U).None }
    fn convert(value: U) -> U { return move value }
    fn optional(value: option.Option(U)) -> option.Option(U) { return move value }
}
fn apply(comptime T: Type, value: T.Item) -> T.Item where T: Codec {
    return Codec.convert(T, value)
}
fn main() {
    print(Codec.convert(Cell(i32), 42))
    print(Codec.convert(Cell(bool), false))
    let some = option.Option(i32).Some(7)
    print(option.unwrap_or(Codec.optional(Cell(i32), some), 0))
    print(option.unwrap_or(Codec.missing(Cell(i32)), 9))
    print(apply(Cell(i32), 42))
}
"""
        imported = 'import "core:option"\nimport lib.{Codec}\n'
        for header, library in ((traits, None), (imported, {"lib.crk": traits})):
            with self.subTest(header=header):
                self.assertEqual(run_main(compile_source(header + source, library)), ["42", "false", "7", "9", "42"])
                for bad in (source.replace("Cell(i32), 42", "Cell(i32), true", 1),
                            source.replace("Cell(i32), some", "Cell(bool), some")):
                    self.assertEqual(self.fault(header + bad, library), "E103")
                self.assertEqual(self.fault(header + source.replace("Cell(i32), 42", "u32, 42", 1), library), "E223")

    def test_associated_function_keeps_method_arguments_after_dispatch(self):
        trait = """pub trait Get {
    fn get(comptime T: Type, x: T) -> T
    fn other(comptime T: Type, x: T) -> T { return x }
    fn count(comptime N: usize) -> usize
}
"""
        source = """type Box(comptime U: Type) { x: U }
impl(comptime U: Type) Get for Box(U) {
    fn get(comptime T: Type, x: T) -> T { return x }
    fn count(comptime M: usize) -> usize { return M }
}
fn take(comptime V: Type) -> i32 where V: Get { return Get.get(V, i32, 24) }
fn main() {
    print(Get.get(Box(i32), u8, 7))
    print(Get.other(Box(i32), i32, 8))
    print(Get.count(Box(i32), 13))
    print(take(Box(i32)))
}
"""
        for header, library in ((trait, None), ("import lib.{Get}\n", {"lib.crk": trait})):
            with self.subTest(header=header):
                self.assertEqual(run_main(compile_source(header + source, library)), ["7", "8", "13", "24"])

    def test_associated_function_checks_distinct_method_arguments_before_erasure(self):
        source = """distinct type UserId = u64
trait Calc { fn add(comptime T: Type, x: T) -> T }
type Number { x: i32 }
impl Calc for Number { fn add(comptime T: Type, x: T) -> T { return x + x } }
fn main() {
    let x = UserId.wrap(3)
    let y = Calc.add(Number, UserId, x)
}
"""
        self.assertEqual(self.fault(source), "E404")

    def test_imported_trait_checks_method_comptime_parameters_like_local_trait(self):
        trait = """pub trait Get {
    type Item
    fn get(self: ref Self) -> Item
    fn active(self: ref Self) -> bool { return true }
}
"""
        library = {"lib.crk": trait}
        for params, head in (("", "Data"), ("(comptime U: Type)", "Box(U)")):
            source = f"""type Data {{ x: i32 }}
type Box(comptime U: Type) {{ x: U }}
impl{params} Get for {head} {{
    fn get(comptime T: Type, self: ref Self) -> i32 {{ return 7 }}
}}
fn main() {{
    let v = {head.replace("Box(U)", "Box(i32)")} {{ x: 1 }}
    print(Get.get(v))
}}
"""
            with self.subTest(head=head):
                self.assertEqual(self.fault(trait + source), "E221")
                self.assertEqual(self.fault("import lib.{Get}\n" + source, library), "E221")
                valid = source.replace("comptime T: Type, ", "")
                self.assertEqual(run_main(compile_source("import lib.{Get}\n" + valid, library)), ["7"])

    def test_impl_head_checks_generic_arity_without_a_receiver_signature(self):
        declarations = """type Pair(comptime T: Type, comptime U: Type) { x: T, y: U }
type Plain { x: i32 }
"""
        for trait in ("trait Key {}", "trait Key { fn active(self: ref Self) -> bool { return true } }"):
            for head in ("impl Key for Pair", "impl(comptime T: Type) Key for Pair(T)",
                         "impl(comptime T: Type) Key for Plain(T)", "impl(comptime T: Type) Key for i32(T)"):
                with self.subTest(trait=trait, head=head):
                    source = declarations + head + " {}\nfn main() {}\n"
                    self.assertEqual(self.fault(trait + "\n" + source), "E130")
        imported = {"data.crk": "pub " + declarations}
        source = """import data.{Pair}
trait Key {}
trait Tagged: Key {}
impl(comptime T: Type) Key for Pair(T) {}
impl(comptime T: Type, comptime U: Type) Tagged for Pair(T, U) {}
fn main() {}
"""
        with self.assertRaises(Fault) as raised:
            compile_source(source, imported)
        self.assertEqual(raised.exception.diagnostic.code, "E130")
        self.assertIn("Pair expects 2 type arguments, found 1", raised.exception.diagnostic.message)
        valid = source.replace("impl(comptime T: Type) Key for Pair(T)",
                               "impl(comptime T: Type, comptime U: Type) Key for Pair(U, T)")
        compile_source(valid + "impl(comptime T: Type) Key for Buffer(T) {}\n", imported)

    def test_associated_function_bounds_follow_the_trait_across_modules(self):
        traits = """pub trait Key {}
pub trait Strong: Key {}
pub trait Read {
    fn take(comptime T: Type, x: T) -> T where T: Key
    fn other(comptime T: Type, x: T) -> T where T: Key { return x }
}
"""
        source = """type Data { x: i32 }
impl Read for Data { fn take(comptime T: Type, x: T) -> T { return x } }
fn main() { print(Read.take(Data, Data, Data { x: 3 }).x) }
"""
        for header, library in ((traits, None), ("import lib.{Read, Key, Strong}\n", {"lib.crk": traits})):
            with self.subTest(header=header):
                self.assertEqual(self.fault(header + source, library), "E223")
                self.assertEqual(self.fault(header + source.replace("Read.take", "Read.other"), library), "E223")
                good = header + "impl Key for Data {}\n" + source
                self.assertEqual(run_main(compile_source(good, library)), ["3"])
                explicit = good.replace("-> T { return x", "-> T where T: Key { return x")
                self.assertEqual(run_main(compile_source(explicit, library)), ["3"])
                stronger = explicit.replace("where T: Key { return x } }", "where T: Strong { return x } }")
                self.assertEqual(self.fault(stronger, library), "E221")
        self.assertEqual(self.fault(traits.replace("where T:", "where Missing:") + source), "E220")

    def test_generic_impl_methods_cannot_strengthen_the_impl_bounds(self):
        traits = """trait Key {}
trait Strong: Key {}
trait Read {
    fn read(self: ref Self) -> i32
    fn other(self: ref Self) -> i32
    fn defaults(self: ref Self) -> i32 { return Read.other(self) }
}
"""
        header = """type Box(comptime T: Type) { x: T }
impl(comptime T: Type) Read for Box(T)"""
        plain = "    fn read(self: ref Self) -> i32 { return 1 }\n"
        extra = "    fn other(self: ref Self) -> i32 where T: Key { return 2 }\n"
        caller = """fn checked(comptime T: Type, a: ref T) -> i32 where T: Read { return Read.other(a) }
fn main() {
    let v = Box(i32) { x: 2 }
    print(checked(v))
    print(Read.defaults(v))
}
"""
        for methods in (plain + extra, extra + plain):
            bad = header + " {\n" + methods + "}\n" + caller
            with self.subTest(methods=methods):
                self.assertEqual(self.fault(traits + bad), "E221")
                library = {"lib.crk": traits.replace("trait ", "pub trait ")}
                self.assertEqual(self.fault("import lib.{Read, Key}\n" + bad, library), "E221")
        # A redundant bound can also follow from a supertrait of the impl bound.
        valid = traits + "impl Key for i32 {}\nimpl Strong for i32 {}\n" + header
        valid += " where T: Strong {\n" + plain + extra + "}\n" + caller
        self.assertEqual(run_main(compile_source(valid)), ["2", "2"])

    def test_direct_generic_method_proves_transitive_supertrait_bounds(self):
        source = """trait Key {}
trait Parent {}
trait Middle: Parent {}
trait Child: Middle { fn read(self: ref Self) -> i32 }
type Box(comptime T: Type) { value: T }
impl Key for i32 {}
impl(comptime T: Type) Parent for Box(T) where T: Key {}
impl(comptime T: Type) Middle for Box(T) {}
impl(comptime T: Type) Child for Box(T) {
    fn read(self: ref Self) -> i32 { return 7 }
}
fn read_box(comptime T: Type, x: ref T) -> i32 where T: Child { return Child.read(x) }
"""
        for call in ("Child.read(v)", "read_box(v)"):
            with self.subTest(call=call):
                main = f"fn main() {{ let v = Box(i32) {{ value: 3 }}\n print({call}) }}\n"
                self.assertEqual(run_main(compile_source(source + main)), ["7"])
                self.assertEqual(self.fault(source + main.replace("Box(i32)", "Box(u8)")), "E223")

    def test_supertrait_bound_provides_its_methods_and_proves_its_bounds(self):
        ir = compile_source(DEFAULTS + "fn same(comptime T: Type, a: ref T, b: ref T) -> bool where T: Equal { return Equal.equal(a, b) }\n"
                            "fn ordered(comptime T: Type, a: ref T, b: ref T) -> bool where T: Ordered {\n"
                            "    return Ordered.less(a, b) or same(T, a, b) or Equal.ne(a, b)\n}\n"
                            "fn marked(comptime T: Type, a: ref T) -> bool where T: Marker { return true }\n"
                            "fn main() { let a = Uid { raw: 1 }\n print(ordered(Uid, a, a))\n print(marked(Uid, a)) }\n")
        self.assertEqual(run_main(ir), ["true", "true"])

    def test_diagnostics(self):
        cases = {
            "E222": DEFAULTS + "impl Equal for i32 { }\nfn main() {}\n",
            "E223": DEFAULTS + "fn main() { let n: i32 = Default.make(i32)\n print(n) }\n",
            "E225": DEFAULTS + "fn same(comptime T: Type, a: ref T) -> bool where T: Marker { return Equal.ne(a, a) }\nfn main() {}\n",
            "E229": DEFAULTS + "impl Ordered for i32 { fn less(self: ref i32, other: ref i32) -> bool { return self < other } }\nfn main() {}\n",
            "E230": "trait A: B { }\ntrait B: A { }\nfn main() {}\n",
            "E231": DEFAULTS + "fn main() { print(Default.make().raw) }\n",
        }
        for code, source in cases.items():
            with self.subTest(code=code): self.assertEqual(self.fault(source), code)
        self.assertEqual(self.fault(DEFAULTS + "fn main() { let n: i32 = 1\n print(Equal.ne(n, n)) }\n"), "E223")
        self.assertEqual(self.fault(DEFAULTS + "fn main() { let n: i32 = 1\n print(n.ne(n)) }\n"), "E228")

    def test_imported_trait_defaults_supertraits_and_empty_impls(self):
        library = ("module lib\npub trait Equal { fn equal(self: ref Self, other: ref Self) -> bool\n"
                   " fn ne(self: ref Self, other: ref Self) -> bool { return Equal.equal(self, other) == false } }\n"
                   "pub trait Ordered: Equal { fn less(self: ref Self, other: ref Self) -> bool }\n"
                   "pub trait Marker { }\n"
                   "export fn marked(comptime T: Type, a: ref T) -> bool where T: Marker { return true }\n")
        main = "module main\nimport lib.{Equal,Ordered,Marker,marked}\ntype Uid { raw: u32 }\n"
        less = "impl Ordered for Uid { fn less(self: ref Uid, other: ref Uid) -> bool { return self.raw < other.raw } }\n"
        ir = compile_source(main + ID_IMPL + less + "impl Marker for Uid { }\n"
                            "fn main() { let a = Uid { raw: 1 }\n print(Equal.ne(a, a))\n print(marked(Uid, a)) }\n", {"lib.crk": library})
        self.assertEqual(run_main(ir), ["false", "true"])
        self.assertEqual(self.fault(main + less + "fn main() {}\n", {"lib.crk": library}), "E229")
        self.assertEqual(self.fault(main + "fn main() { let a = Uid { raw: 1 }\n print(marked(Uid, a)) }\n", {"lib.crk": library}), "E223")

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_fixtures_agree_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        root = Path(__file__).resolve().parent / "pass"
        expected = {
            "traits-method-bounds.crk": ["42", "7"],
            "traits-associated-operands.crk": ["42", "true", "true", "false"],
            "traits-default-associated.crk": ["4", "5", "42"],
            "traits-slice-arguments.crk": ["2", "3", "true", "-7", "42"],
            "traits-defaults.crk": ["true", "false", "7", "true", "false", "true", "false", "42", "7", "1", "2", "42", "true", "1"],
            "traits-defaults-modules.crk": ["true", "false", "true", "true", "8", "9", "true", "false", "1", "13"],
        }
        for name, output in expected.items():
            with self.subTest(fixture=name), tempfile.TemporaryDirectory() as folder:
                (Path(folder) / "support").mkdir()
                shutil.copy(root / "support" / "trait_defaults.crk", Path(folder) / "support")
                results = fuzz.execute((root / name).read_text(), folder)
                self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                self.assertFalse(fuzz.divergence(results), results)
                self.assertEqual(results["interpreter"]["status"], "exit:0")
                self.assertEqual(results["interpreter"]["output"].decode().split(), output)

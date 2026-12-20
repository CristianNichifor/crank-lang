"""Concrete associated annotations resolve in the module that mentions them."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.frontend import Fault, compile_source as check_inline
from crank_lang.frontend.modules import ParseCache, compile_path
from test_traits import compile_source, run_main


LIB = """pub trait Read {
    type Item
    fn read(self: ref Self) -> Item
}
pub type Source { value: i32 }
impl Read for Source {
    fn read(self: ref Source) -> i32 { return self.value }
}
"""
MAIN = """import lib.{Source, Read}
fn get(source: ref Source) -> Source.Item { return Read.read(source) }
fn main() {
    let source = Source { value: 42 }
    let item: i32 = get(ref source)
    print(item)
}
"""


class ConcreteAssociatedTests(unittest.TestCase):
    def reject(self, code, source, extra=None):
        with self.assertRaises(Fault) as caught: compile_source(source, extra)
        self.assertEqual(caught.exception.diagnostic.code, code)

    def test_inline_uses_the_same_bindings_as_a_file_without_imports(self):
        path = Path(__file__).parent / "pass" / "traits-concrete-associated.crk"
        source = path.read_text()
        _, _, _, diagnostics = check_inline(source)
        self.assertEqual(diagnostics, [])
        _, _, _, diagnostics = check_inline(source.replace("Source.Item", "Source.Unknown"))
        self.assertEqual([d.code for d in diagnostics], ["E392"])

    def test_distinct_wrapper_is_not_a_record(self):
        lib = LIB.replace("type Source { value: i32 }", "distinct type Source = i32")
        lib = lib.replace("self.value", "Source.unwrap(self)")
        self.reject("E392", MAIN.replace("Source { value: 42 }", "Source.wrap(42)"), {"lib.crk": lib})

    def test_describe_accepts_imported_projection_as_generic_field(self):
        source = """import lib.{Source, Read}
import "core:format" as fmt
type Key(comptime T: Type) { value: T }
impl(comptime T: Type) fmt.Describe for Key(T) where T: fmt.Describe from fields
fn main() -> fmt.Error!void {
    mut scratch = [64]u8 { repeat 0 }
    mut out = fmt.Writer { out: scratch[0..], used: 0 }
    let item = Key(Source.Item) { value: 42 }
    try fmt.Describe.describe(item, mut out)
    print(out.used)
}
"""
        library = {"lib.crk": LIB}
        self.assertEqual(run_main(compile_source(source, library)), [str(len("Key { value: 42 }"))])
        self.reject("E392", source.replace(", Read", ""), library)
        self.reject("E204", source, {"lib.crk": LIB.replace("pub trait", "trait")})

    def test_selected_owner_needs_a_visible_trait(self):
        library = {"lib.crk": LIB}
        self.assertEqual(run_main(compile_source(MAIN, library)), ["42"])
        self.reject("E392", MAIN.replace(", Read", ""), library)
        self.reject("E392", MAIN.replace("Source.Item", "Source.Unknown"), library)
        self.reject("E103", MAIN.replace("item: i32", "item: bool"), library)

    def test_exported_alias_and_signature_keep_the_declaring_module_identity(self):
        library = {"lib.crk": LIB + """
pub type Number = Source.Item
pub fn pull(v: Source.Item) -> Source.Item { return v }
"""}
        source = """import lib.{Number, pull}
fn main() { let n: Number = pull(42) print(n) }
"""
        self.assertEqual(run_main(compile_source(source, library)), ["42"])

    def test_nested_type_operands_and_constructor(self):
        source = """import lib.{Read, Source}
enum Answer(comptime T: Type) { Found(T), Missing }
fn keep(comptime T: Type, value: T) -> T { return value }
fn main() {
    let x = keep(Source.Item, 42)
    let y: Answer(Source.Item) = keep(Answer(Source.Item), Answer(Source.Item).Found(x))
    print(y == Answer(i32).Found(42))
}
"""
        library = {"lib.crk": LIB}
        self.assertEqual(run_main(compile_source(source, library)), ["true"])
        for operand in ["keep(Source.Item,", "keep(Answer(Source.Item),", "Answer(Source.Item).Found"]:
            self.reject("E392", source.replace(operand, operand.replace("Item", "Wrong")), library)
        self.reject("E130", source.replace("keep(Source.Item,", "keep(x.member,"), library)

    def test_ambiguity_even_when_impl_types_agree(self):
        path = Path(__file__).parent / "reject" / "trait-projection-ambiguous.crk"
        self.reject("E392", path.read_text())

    def test_circular_and_unfixed_projections_are_rejected(self):
        self.reject("E392", LIB.replace("-> i32", "-> Source.Item") + "fn main() {}")
        self.reject("E392", LIB.split("impl Read")[0] + "fn value() -> Source.Item { return 1 }")

    def test_enum_item_bound_in_a_parameter(self):
        source = """trait Accept {
    type Item
    fn accepts(self: ref Self, value: Item) -> bool
}
enum Mode { Small, Any }
impl Accept for Mode {
    fn accepts(self: ref Mode, value: u32) -> bool { return self == Mode.Any or value < 10 }
}
impl Equal for Mode from fields
fn main() {
    let mode = Mode.Small
    let x: Mode.Item = 4
    print(Accept.accepts(mode, x))
}
"""
        self.assertEqual(run_main(compile_source(source)), ["true"])

    def test_edited_impl_signature_matches_fresh_resolution(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text(MAIN)
            lib = entry.with_name("lib.crk")
            cache = ParseCache()
            for ty, expected in [("i32", []), ("u32", ["E103"]), ("i32", [])]:
                lib.write_text(LIB.replace("i32", ty))
                snapshots = []
                for session in (cache, None):
                    _, _, errors, _ = compile_path(entry, parse_cache=session)
                    snapshots.append([(d.code, d.message) for d in errors])
                    self.assertEqual([d.code for d in errors[:1]], expected)
                self.assertEqual(*snapshots)

"""The interface of a module: what crank api prints, and which edits change the hash of an item."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.semantics.module_interface import Interface  # noqa: E402
from crank_lang.tooling.module_api import _Declarations, api_text  # noqa: E402

GOLDEN = ROOT / "tests/interfaces"
MODULE = '''module demo
import "core:sort"
import "base:mem"
pub const LIMIT: i32 = 3 + 4
pub const SIZES: [2]Size = [2]Size { Size { w: 1, h: 2 }, Size { w: 3, h: 4 } }
const START: Size = Size { w: 7, h: 8 }
pub type Bytes = []u8
pub distinct type Meters = i32
pub type Size { w: i32, h: i32 }
type Hidden { x: i32 }
type Alone { x: i32 }
pub enum Shape(comptime T: Type) { Dot, Rect { a: T, b: i32 }, One(T) }
pub error Error { include mem.Error, Bad = "bad m1__x" }
pub trait Named {
    fn name(self: ref Self) -> i32
    fn twice(self: ref Self) -> i32 { return 2 }
}
impl Named for Size { fn name(self: ref Size) -> i32 { return self.w } }
pub context Ctx { n: i32 }
pub fn generic(comptime T: Type, comptime N: usize, a: ref T, c: [N]T) -> mem.Error!i32 where T: sort.Ordered, N >= 1 {
    return helper(START.w)
}
pub fn plain(x: Hidden, change: own fn(i32) -> i32) -> i32 using Ctx { return 1 }
export fn lines(
    out: mut []u8, // a note
) -> Error!void { return }
fn helper(n: i32) -> i32 { return n }
fn unused() -> i32 { return 4 }
pub(package) fn near() {}
'''
TEXT = '''pub const LIMIT: i32 = 3 + 4
pub const SIZES: [2]Size = [2]Size { Size { w: 1, h: 2 }, Size { w: 3, h: 4 } }
pub type Bytes = []u8
pub distinct type Meters = i32
pub type Size { w: i32, h: i32 }
type Hidden { x: i32 }
pub enum Shape(comptime T: Type) { Dot, Rect { a: T, b: i32 }, One(T) }
pub error Error { include mem.Error, Bad = "bad m1__x" }
pub trait Named {
    fn name(self: ref Self) -> i32
    fn twice(self: ref Self) -> i32 { }
}
impl Named for Size { fn name(self: ref Size) -> i32 }
pub context Ctx { n: i32 }
pub fn generic(comptime T: Type, comptime N: usize, a: ref T, c: [N]T) -> mem.Error!i32 where T: sort.Ordered, N >= 1
pub fn plain(x: Hidden, change: own fn(i32) -> i32) -> i32 using Ctx
pub fn lines(
    out: mut []u8,
) -> Error!void
pub(package) fn near()
'''
FACTS = '''import "base:mem"
import "base:cleanup"
import near.{Inner, twice}
pub type Row { left: i32 }
pub type Loud { data: Buffer(u8) }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Loud) { print("gone") } }
pub type Window { text: []u8 }
pub type Names { rows: Buffer(Buffer(u8)) }
pub type Holder { inner: Inner }
pub type Later { act: own fn(i32) -> i32 }
pub distinct type Path = Buffer(u8)
pub fn first(a: []u8, b: []u8) -> []u8 { return a }
pub fn title() -> []u8 { return "x" }
pub fn window(text: []u8) -> Window { return Window { text: text } }
pub fn add(names: mut Names, item: Buffer(u8)) -> mem.Error!void { try buffer.push(mut names.rows, move item) }
pub fn fill(space: mut Allocator, other: mut Allocator) -> mem.Error!Buffer(u8) { return buffer.reserve(u8, mut space, 8) }
pub fn insert(rows: mut Slab(Row), more: mut Slab(Row)) -> mem.SlabError!Id(Row) { return try slab_push(mut rows, Row { left: 1 }) }
pub fn left(rows: ref Slab(Row), more: ref Slab(Row), at: Id(Row)) -> i32 { return rows[at].left }
pub fn reset(rows: mut Slab(Row), more: mut Slab(Row)) { slab_clear(mut rows) }
pub fn say() { print("x") }
pub fn end(loud: Loud) {}
pub fn half(x: i32) -> i32 { return twice(helper(x)) / 2 }
pub fn below_ten(x: i32) -> bool { return x > 0 and x < 10 }
pub fn room(names: mut Names) -> mem.Error!void { try buffer.grow(mut names.rows, 8) }
pub fn call(act: own fn(i32) -> i32) -> i32 { return act(1) }
pub fn make(space: mut Arena, k: i32) -> mem.ArenaError!own fn(i32) -> i32 {
    return try closure_in(mut space, fn[copy k](n: i32) -> i32 { return n + k })
}
fn helper(x: i32) -> i32 { return x * 3 }
'''
NEAR = "pub type Inner { x: i32 }\npub fn twice(x: i32) -> i32 { return x * 2 }\n"
FACTS_TEXT = '''pub type Row { left: i32 }
pub type Loud { data: Buffer(u8) }
    // owns memory
    // its Cleanup reaches: output
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Loud) }
    // cleanup: reaches: output
pub type Window { text: []u8 }
    // holds: view
pub type Names { rows: Buffer(Buffer(u8)) }
    // owns memory
pub type Holder { inner: Inner }
pub type Later { act: own fn(i32) -> i32 }
    // holds: function
    // its Cleanup: unknown
pub distinct type Path = Buffer(u8)
    // owns memory
pub fn first(a: []u8, b: []u8) -> []u8
    // result: view of a
pub fn title() -> []u8
    // result: view of static data
pub fn window(text: []u8) -> Window
    // result: view of text
pub fn add(names: mut Names, item: Buffer(u8)) -> mem.Error!void
    // names keeps: item
    // uses: memory of names
pub fn fill(space: mut Allocator, other: mut Allocator) -> mem.Error!Buffer(u8)
    // result: memory of space
    // uses: memory of space
pub fn insert(rows: mut Slab(Row), more: mut Slab(Row)) -> mem.SlabError!Id(Row)
    // result: id of rows
pub fn left(rows: ref Slab(Row), more: ref Slab(Row), at: Id(Row)) -> i32
    // at: id of rows
pub fn reset(rows: mut Slab(Row), more: mut Slab(Row))
    // ends the ids of: rows
pub fn say()
    // reaches: output
pub fn end(loud: Loud)
    // reaches: output
pub fn half(x: i32) -> i32
pub fn below_ten(x: i32) -> bool
pub fn room(names: mut Names) -> mem.Error!void
    // uses: memory of names
pub fn call(act: own fn(i32) -> i32) -> i32
    // unknown
pub fn make(space: mut Arena, k: i32) -> mem.ArenaError!own fn(i32) -> i32
    // unknown
'''
# An edit of FACTS without a change of a declaration, and the facts that it changes.
INFERRED = [
    ('{ return a }', '{ return b }', {'first borrow'}),
    ('{ return "x" }', '{ return "y" }', set()),
    ('{ text: text }', '{ text: "x" }', {'window borrow', 'window effects'}),
    ('{ try buffer.push(mut names.rows, move item) }', '{ }', {'add borrow', 'add effects', 'add task'}),
    ('u8, mut space, 8)', 'u8, mut other, 8)', {'fill borrow', 'fill effects'}),
    ('u8, mut space, 8)', 'u8, mut space, 9)', set()),
    ('slab_push(mut rows', 'slab_push(mut more', {'insert borrow'}),
    ('{ return rows[at]', '{ return more[at]', {'left borrow'}),
    ('slab_clear(mut rows)', 'slab_clear(mut more)', {'reset borrow'}),
    ('{ print("x") }', '{ }', {'say effects', 'say task'}),
    ('{ print("x") }', '{ print("y") }', set()),
    ('{ print("gone") }', '{ }', {'Loud effects', 'cleanup__Cleanup__Loud__cleanup effects', 'cleanup__Cleanup__Loud__cleanup task', 'end effects', 'end task'}),
    ('helper(x)) / 2', 'helper(x)) / 4', set()),
    ('return x * 3', 'return x * 3 * 3', {'half task'}),
    ('return x * 3', 'mut i = x\n    while i > 9 { i -= 1 }\n    return i', {'half effects', 'half task'}),
    ('x < 10', 'x < 20', {'below_ten emit'}),
    ('{ try buffer.grow(mut names.rows, 8) }', '{ mut heap = system_allocator() try buffer.push(mut names.rows, try buffer(u8, mut heap, 1)) }', {'room borrow', 'room effects', 'room emit', 'room task'}),
    ('n + k', 'n - k', set()),
]
# An edit of MODULE, and the items whose declared hash it changes.
EDITS = [
    ("{ return 1 }", "{ return 2 }", set()),
    ("fn unused() -> i32 { return 4 }", "", set()),
    ("type Alone { x: i32 }", "type Alone { x: i64 }", set()),
    ("{ return self.w }", "{ return self.h }", set()),
    ("3 + 4", "4 + 3", set()),
    ("3 + 4", "3 + 5", {"LIMIT"}),
    ("w: 3", "w: 5", {"SIZES@const"}),
    ("w: 7", "w: 9", {"START@const"}),
    ("[]u8\npub distinct", "[]i8\npub distinct", {"Bytes"}),
    ("Meters = i32", "Meters = i64", {"Meters"}),
    ("Size { w: i32, h", "Size { private w: i32, h", {"Size"}),
    ("Hidden { x", "Hidden { y", {"Hidden"}),
    ("b: i32 }", "b: i64 }", {"Shape@Rect"}),
    ("bad m1__x", "bad m2__x", {"Error"}),
    ("return 2 }\n}", "return 3 }\n}", {"Named__twice"}),
    ("{ n: i32 }", "{ n: i64 }", {"Ctx"}),
    ("N >= 1", "N >= 2", {"generic"}),
    ("a: ref T", "a: T", {"generic"}),
    ("helper(START.w)", "helper(START.h)", {"generic"}),
    ("helper(START.w)", "START.w", {"generic", "helper"}),
    ("mem.Error!i32", "Error!i32", {"generic"}),
    ("own fn(i32)", "own fn(i64)", {"plain"}),
    (" using Ctx", "", {"plain"}),
    ("out: mut []u8", "out: []u8", {"lines"}),
    ("pub(package) fn near", "pub fn near", {"near"}),
    ("pub(package) fn near() {}", "", {"near"}),
]


class ModuleInterfaceTest(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.file = Path(held.name) / "demo.crk"

    def document(self, source):
        self.file.write_text(source)
        return Interface(self.file).document()

    def crank(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "crank"), "api", *map(str, arguments)], capture_output=True, text=True)

    def test_the_text_of_five_library_modules(self):
        for saved in sorted(GOLDEN.glob("*.txt")):
            with self.subTest(saved.stem):
                path = ROOT / "core" / f"{saved.stem}.crk"
                self.assertEqual(api_text(path.read_text(), Interface(path)), saved.read_text(), f"crank api {path} > {saved}")
        self.assertEqual(len(list(GOLDEN.glob("*.txt"))), 5)

    def test_the_text_has_the_declarations_without_comments_and_bodies(self):
        self.assertEqual(api_text(MODULE), TEXT)

    def test_only_a_change_that_importers_see_changes_a_hash(self):
        hashes = lambda document: {name: item["hash"]["declared"] for name, item in document["items"].items()}
        first = self.document(MODULE)
        for old, new, changed in EDITS:
            with self.subTest(f"{old} -> {new}"):
                self.assertEqual(MODULE.count(old), 1)
                after = self.document(MODULE.replace(old, new))
                before, now = hashes(first), hashes(after)
                self.assertEqual({name for name in before.keys() | now.keys() if before.get(name) != now.get(name)}, changed)
                self.assertEqual(first["hash"] != after["hash"], bool(changed))

    def test_an_edit_of_a_body_changes_only_the_facts_that_differ(self):
        (self.file.parent / "near.crk").write_text(NEAR)
        hashes = lambda document: {f"{name} {group}": held for name, item in document["items"].items() for group, held in item["hash"].items()}
        first = hashes(self.document(FACTS))
        for old, new, changed in INFERRED:
            with self.subTest(f"{old} -> {new}"):
                self.assertEqual(FACTS.count(old), 1)
                after = hashes(self.document(FACTS.replace(old, new)))
                self.assertEqual({name for name in first.keys() | after.keys() if first.get(name) != after.get(name)}, changed)

    def test_a_type_of_another_module_changes_the_facts_of_its_holder(self):
        (self.file.parent / "near.crk").write_text(NEAR)
        first = self.document(FACTS)["items"]
        (self.file.parent / "near.crk").write_text(NEAR.replace("x: i32 }", "x: Buffer(u8) }"))
        after = self.document(FACTS)["items"]
        self.assertEqual({name for name in first if first[name] != after[name]}, {"Holder"})
        self.assertEqual((first["Holder"]["declared"]["facts"]["owns"], after["Holder"]["declared"]["facts"]["owns"]), (False, True))

    def test_the_text_has_the_facts_a_caller_needs(self):
        (self.file.parent / "near.crk").write_text(NEAR)
        self.file.write_text(FACTS)
        self.assertEqual(api_text(FACTS, Interface(self.file)), FACTS_TEXT)
        self.assertNotIn("//", self.crank(self.file, "--declared").stdout)
        declared = json.loads(self.crank(self.file, "--declared", "--json").stdout)["items"]
        self.assertEqual({key for item in declared.values() for key in item}, {"hash", "declared"})

    def test_an_arena_of_the_function_itself_uses_system_memory(self):
        source = """import "base:mem"
pub fn work(size: usize, other: mut Arena) -> mem.ArenaError!i32 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, size)
    mut row = try buffer.reserve(i32, mut space, 1)
    try buffer.push(mut row, 1)
    return row[0]
}
"""
        self.file.write_text(source, encoding="utf-8")
        self.assertEqual(api_text(source, Interface(self.file)).splitlines()[1:], ["    // uses: system memory"])

    def test_what_cannot_be_known_is_written_as_unknown(self):
        # A module that calls an own fn cannot see the closures that other modules make.
        items = self.document('pub extern "C" fn away(x: i32) -> i32;\n')["items"]
        self.assertEqual({items["away"][group] for group in ("borrow", "effects", "task", "emit")}, {"unknown"})
        (self.file.parent / "near.crk").write_text(NEAR)
        items = self.document(FACTS)["items"]
        for name in ("call", "make"): self.assertEqual({items[name][group] for group in ("borrow", "effects", "task", "emit")}, {"unknown"})
        self.assertEqual(items["Later"]["effects"], "unknown")

    def test_importers_get_the_body_of_a_leaf_of_the_library(self):
        items = Interface(ROOT / "core/host.crk").items
        self.assertEqual(items["can_read"]["emit"]["inline"][0]["kind"], "return")
        self.assertIsNone(Interface(ROOT / "core/dir.crk").items["open_dir"]["emit"]["inline"])

    def test_order_and_comments_change_nothing(self):
        # core:map has locals that the compiler names by their place in the source.
        for name, source in {"demo": MODULE, **{name: (ROOT / f"core/{name}.crk").read_text() for name in ("map", "pool", "sort")}}.items():
            with self.subTest(name):
                parser = _Declarations(source)
                parser.program()
                heads, others = [], []
                for node, tokens in parser.spans:
                    (heads if node.kind in {"module", "import"} else others).append(source[tokens[0].start:tokens[-1].end])
                moved = "\n// moved\n".join(heads + others[::-1]) + " // end\n"
                self.assertEqual(self.document(source), self.document(moved))

    def test_an_interface_does_not_hold_where_the_module_lies(self):
        text = json.dumps(self.document(MODULE))
        self.assertNotIn(str(self.file.parent), text)
        self.assertIn("core:sort::Ordered", text)
        self.assertIsNone(re.search(r"\bm\d+__(?!x)", text))

    def test_the_order_of_the_fields_of_a_record_literal_counts(self):
        source = "pub type P { a: i32, b: i32 }\npub fn make(comptime T: Type) -> P { return P { a: 1, b: 2 } }\n"
        self.assertNotEqual(self.document(source)["hash"], self.document(source.replace("a: 1, b: 2", "b: 2, a: 1"))["hash"])

    def test_opt_in_effects_annotate_signatures_outside_the_interface_hash(self):
        self.file.write_text("""
fn emit(n: i32) { print(n) }
pub fn show(n: i32) { emit(n) }
pub fn constant() -> i32 { return 7 }
pub fn identity(comptime T: Type, value: T) -> T { return value }
pub trait Report { fn report(self: ref Self) }
pub type Item { value: i32 }
impl Report for Item {
    fn report(self: ref Self) { show(self.value) }
}
""")
        plain = self.crank(self.file)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertNotIn("inferred effects", plain.stdout)
        shown = self.crank(self.file, "--effects")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("pub fn show(n: i32)\n    // reaches: output\n    // inferred effects: io", shown.stdout)
        self.assertIn("pub fn constant() -> i32\n    // inferred effects: none tracked", shown.stdout)
        self.assertIn("pub fn identity(comptime T: Type, value: T) -> T\n    // inferred effects: unavailable", shown.stdout)

        self.assertIn("// report: inferred effects: io", shown.stdout)

        plain_json = json.loads(self.crank(self.file, "--json").stdout)
        shown_json = json.loads(self.crank(self.file, "--json", "--effects").stdout)
        effects = shown_json.pop("inferred_effects")
        self.assertEqual(shown_json, plain_json)
        self.assertEqual(Interface(self.file, include_may_effects=True).may_effects, effects)
        self.assertTrue(effects["show"]["may_io"])
        self.assertIn("callee:emit", effects["show"]["reasons"])
        self.assertFalse(effects["constant"]["may_unknown"])
        self.assertIsNone(effects["identity"])

        saved = self.file.with_suffix(".txt")
        saved.write_text(shown.stdout)
        self.assertEqual(self.crank(self.file, "--effects", "--check", saved).returncode, 0)
        self.assertEqual(self.crank(self.file, "--effects", "--declared").returncode, 2)

    def test_the_command_compares_with_a_saved_copy(self):
        self.file.write_text(MODULE)
        saved = self.file.with_suffix(".txt")
        shown = self.crank(self.file)
        self.assertEqual((shown.returncode, shown.stdout), (0, api_text(MODULE, Interface(self.file))), shown.stderr)
        self.assertEqual(json.loads(self.crank(self.file, "--json").stdout), Interface(self.file).document())
        saved.write_text(shown.stdout)
        same = self.crank(self.file, "--check", saved)
        self.assertEqual((same.returncode, same.stdout), (0, ""), same.stderr)
        self.file.write_text(MODULE.replace("a: ref T", "a: T"))
        other = self.crank(self.file, "--check", saved)
        self.assertEqual(other.returncode, 1)
        self.assertIn("-pub fn generic(comptime T: Type, comptime N: usize, a: ref T", other.stdout)
        self.file.write_text("pub fn f() -> i32 { return x }\n")
        wrong = self.crank(self.file)
        self.assertEqual((wrong.returncode, wrong.stdout), (1, ""))
        self.assertIn("E101", wrong.stderr)


if __name__ == "__main__":
    unittest.main()

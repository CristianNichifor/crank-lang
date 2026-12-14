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
pub fn generic(comptime T: Type, comptime N: usize, a: ref T, c: [N]T) -> mem.Error!i32 where T: sort.Ord, N >= 1 {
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
pub fn generic(comptime T: Type, comptime N: usize, a: ref T, c: [N]T) -> mem.Error!i32 where T: sort.Ord, N >= 1
pub fn plain(x: Hidden, change: own fn(i32) -> i32) -> i32 using Ctx
pub fn lines(
    out: mut []u8,
) -> Error!void
pub(package) fn near()
'''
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
                self.assertEqual(api_text(path.read_text()), saved.read_text(), f"crank api {path} > {saved}")
        self.assertEqual(len(list(GOLDEN.glob("*.txt"))), 5)

    def test_the_text_has_the_declarations_without_comments_and_bodies(self):
        self.assertEqual(api_text(MODULE), TEXT)

    def test_only_a_change_that_importers_see_changes_a_hash(self):
        hashes = lambda document: {name: item["declared"] for name, item in document["items"].items()}
        first = self.document(MODULE)
        for old, new, changed in EDITS:
            with self.subTest(f"{old} -> {new}"):
                self.assertEqual(MODULE.count(old), 1)
                after = self.document(MODULE.replace(old, new))
                before, now = hashes(first), hashes(after)
                self.assertEqual({name for name in before.keys() | now.keys() if before.get(name) != now.get(name)}, changed)
                self.assertEqual(first["hash"] != after["hash"], bool(changed))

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
        self.assertIn("core:sort::Ord", text)
        self.assertIsNone(re.search(r"\bm\d+__(?!x)", text))

    def test_the_order_of_the_fields_of_a_record_literal_counts(self):
        source = "pub type P { a: i32, b: i32 }\npub fn make(comptime T: Type) -> P { return P { a: 1, b: 2 } }\n"
        self.assertNotEqual(self.document(source)["hash"], self.document(source.replace("a: 1, b: 2", "b: 2, a: 1"))["hash"])

    def test_the_command_compares_with_a_saved_copy(self):
        self.file.write_text(MODULE)
        saved = self.file.with_suffix(".txt")
        shown = self.crank(self.file)
        self.assertEqual((shown.returncode, shown.stdout), (0, TEXT), shown.stderr)
        self.assertEqual(json.loads(self.crank(self.file, "--json").stdout), Interface(self.file).document())
        saved.write_text(TEXT)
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

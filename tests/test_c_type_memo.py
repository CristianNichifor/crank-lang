"""The C emitter's memo of type spellings and layout assertions changes no emitted byte."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from crank_lang.backends.c.backend import CBackend, CTYPES
from crank_lang.frontend.frontend import Ty
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import ProgramIR, lower

PROGRAM = """import "base:mem"

error Bad { Empty = "empty", Range = "range" }
error Load { include mem.Error, include Bad }

type Pair(comptime T: Type) { left: T, right: T }
type Point { x: i32, y: i64, tag: u8 }
type Box { origin: Point, cells: [4]u16, pair: Pair(Point), ok: bool }

fn make(x: i32) -> Point { return Point { x: x, y: x as i64, tag: 1 } }

fn sum(items: []Point) -> i64 {
    mut total: i64 = 0
    for p in items { total += p.y + p.x as i64 }
    return total
}

fn first(items: []Point) -> Bad!Point {
    if items.len == 0 { fail Bad.Empty }
    return items[0]
}

fn bump(box: mut Box, by: i32) { box.origin.x += by }
fn apply(p: Point, f: ref fn(Point) -> i64) -> i64 { return f(p) }

fn fill(heap: mut Allocator, n: usize) -> Load!i64 {
    mut out = try buffer.reserve(Point, mut heap, n)
    for k in 0..n { try buffer.push(mut out, make(k as i32)) }
    let a = try first(out)
    let pair = Pair(Point) { left: a, right: make(2) }
    mut box = Box { origin: a, cells: [4]u16 { 1, 2, 3, 4 }, pair: pair, ok: true }
    bump(mut box, 3)
    let scale: i64 = 5
    let extra = apply(box.origin, fn [copy scale](p) { return p.y * scale })
    return sum(out) + box.pair.right.y + box.cells[1] as i64 + extra
}

fn main() -> Load!void {
    mut heap = system_allocator()
    print(try fill(mut heap, 3))
}
"""


class Unmemoized(CBackend):
    """The emitter as it was before the memo: every request takes the full path."""
    def ctype(self, ty):
        if ty.name in CTYPES: return CTYPES[ty.name]
        return self.spell_ctype(ty)

    def layout_assertion(self, ty, target):
        return self.checked_layout(ty, target)


def nested_records(depth=6):
    records, previous = {}, Ty("u8")
    for i in range(depth):
        name = f"Level{i}"
        records[name] = SimpleNamespace(kind="record", children=[
            SimpleNamespace(value=field, attrs={"type": previous}) for field in ("left", "right")])
        previous = Ty(name)
    return records, previous


class CTypeMemo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.entry = Path(folder.name) / "main.crk"
        cls.entry.write_text(PROGRAM, encoding="utf-8")

    def emitted(self, kind, debug=False):
        _, checker, diagnostics, _ = ModuleLoader().load(self.entry)
        self.assertEqual(diagnostics, [])
        backend = kind(lower(checker), profile="hosted")
        if debug:
            backend.report_traps()
            backend.debug_lines = True
        source, manifest = backend.generate()
        return backend, source, manifest

    def test_emitted_c_matches_the_unmemoized_emitter(self):
        for debug in (False, True):
            with self.subTest(debug=debug):
                plain, plain_source, plain_manifest = self.emitted(Unmemoized, debug)
                memo, source, manifest = self.emitted(CBackend, debug)
                self.assertEqual(source, plain_source)
                self.assertEqual(manifest, plain_manifest)
                # Declaration order is the order of self.types, so compare it as a sequence.
                self.assertEqual(list(memo.types.items()), list(plain.types.items()))
                self.assertEqual(memo.native_header, plain.native_header)
                self.assertEqual(memo.native_modules, plain.native_modules)
                self.assertEqual(memo.layout_assertions(), plain.layout_assertions())
                self.assertEqual(memo.layout_manifest(), plain.layout_manifest())
                self.assertGreater(len(memo.types), 3)

    def test_repeated_emission_is_deterministic(self):
        self.assertEqual(self.emitted(CBackend)[1], self.emitted(CBackend)[1])

    def test_every_memoized_spelling_is_what_the_full_path_returns(self):
        backend, _, _ = self.emitted(CBackend)
        self.assertTrue(backend.ctype_spellings)
        for ty, spelling in backend.ctype_spellings.items():
            self.assertNotIn(ty.name, CTYPES)
            self.assertEqual(backend.spell_ctype(ty), spelling, str(ty))
        self.assertTrue(backend.layout_assertion_lines)
        for (ty, target), lines in backend.layout_assertion_lines.items():
            self.assertEqual(list(lines), backend.checked_layout(ty, target), str(ty))

    def test_a_repeat_skips_the_full_path_and_leaves_the_declarations_alone(self):
        records, top = nested_records()
        backend = CBackend(ProgramIR(records=records))
        calls = []
        full = backend.spell_ctype
        backend.spell_ctype = lambda ty: (calls.append(ty), full(ty))[1]
        name = backend.ctype(top)
        declared = list(backend.types.items())
        self.assertEqual([str(ty) for ty in backend.types], [f"Level{i}" for i in range(6)])
        first = len(calls)
        # An equal type that is another object is the same type.
        self.assertEqual(backend.ctype(Ty("Level5")), name)
        self.assertEqual(backend.ctype(top), name)
        self.assertEqual(len(calls), first)
        self.assertEqual(list(backend.types.items()), declared)
        self.assertEqual(backend.ctype(Ty("i32")), CTYPES["i32"])
        self.assertNotIn(Ty("i32"), backend.ctype_spellings)

    def test_c_boundary_types_keep_their_spelling(self):
        pointer = Ty("Ptr", args=(Ty("u8"),))
        callback = Ty("CFn", args=(Ty("fn", Ty("i32"), None, (Ty("i32"), Ty("i64"))),))
        memo, plain = CBackend(ProgramIR(records={})), Unmemoized(ProgramIR(records={}))
        for ty in (pointer, callback, pointer, callback):
            self.assertEqual(memo.ctype(ty), plain.ctype(ty))
        self.assertEqual(list(memo.types.items()), list(plain.types.items()))
        self.assertEqual(len(memo.types), 1)
        self.assertIn("(*", memo.types[callback][1])

    def test_a_failed_type_is_not_memoized(self):
        memo, plain = CBackend(ProgramIR(records={})), Unmemoized(ProgramIR(records={}))
        missing = Ty("Missing")
        for backend in (memo, plain):
            with self.assertRaises(ValueError):
                backend.ctype(missing)
        self.assertNotIn(missing, memo.ctype_spellings)
        # What a later request sees is the unmemoized emitter's answer too.
        self.assertEqual(memo.ctype(missing), plain.ctype(missing))
        self.assertEqual(memo.types, plain.types)

    def test_layout_assertions_are_rendered_once_per_type_and_target(self):
        records, top = nested_records()
        backend = CBackend(ProgramIR(records=records))
        renders = []
        full = backend.checked_layout
        backend.checked_layout = lambda ty, target: (renders.append((ty, target)), full(ty, target))[1]
        native = backend.layout_assertion(top, "native64")
        self.assertIs(backend.layout_assertion(Ty("Level5"), "native64"), native)
        wasm = backend.layout_assertion(top, "wasm32")
        self.assertEqual(renders, [(top, "native64"), (top, "wasm32")])
        self.assertIsInstance(native, tuple)  # shared between callers, so not theirs to change
        self.assertEqual(list(native), full(top, "native64"))
        self.assertEqual(list(wasm), full(top, "wasm32"))
        # A target is part of the key: a slice holds a pointer, 8 bytes or 4.
        view = Ty("slice", Ty("u8"))
        self.assertNotEqual(backend.layout_assertion(view, "native64"), backend.layout_assertion(view, "wasm32"))
        self.assertEqual(list(backend.layout_assertion(view, "wasm32")), full(view, "wasm32"))

    def test_the_memo_belongs_to_one_emitter(self):
        records, top = nested_records()
        one, other = CBackend(ProgramIR(records=records)), CBackend(ProgramIR(records=records))
        one.ctype(top)
        one.layout_assertion(top, "native64")
        self.assertEqual(other.ctype_spellings, {})
        self.assertEqual(other.layout_assertion_lines, {})
        self.assertIsNot(one.ctype_spellings, other.ctype_spellings)
        for name in ("ctype_spellings", "layout_assertion_lines"):
            self.assertIn(name, vars(one))
            self.assertFalse(hasattr(CBackend, name), name)
        # The same name is a different record in another program.
        changed = dict(records, Level0=SimpleNamespace(kind="record", children=[
            SimpleNamespace(value="only", attrs={"type": Ty("u64")})]))
        fresh = CBackend(ProgramIR(records=changed))
        fresh.ctype(top)
        self.assertNotEqual(fresh.types[Ty("Level0")][1], one.types[Ty("Level0")][1])
        self.assertNotEqual(fresh.layout_assertion(Ty("Level0"), "native64"),
                            one.layout_assertion(Ty("Level0"), "native64"))


if __name__ == "__main__":
    unittest.main()

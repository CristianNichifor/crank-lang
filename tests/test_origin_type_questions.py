"""The origin pass asks its type and intrinsic questions once, and answers as before.

Each test restates the unshared computation and compares it with the shared one
on real declarations, or checks that a diagnostic the shortcuts sit beside is
still reported with its code, message and source position.
"""
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.frontend import (
    ALLOCATOR_INTRINSICS, ARENA_INTRINSICS, BUFFER_MUTATION_INTRINSICS, BYTE_BUILDER_MUTATION_INTRINSICS,
    NUMBERS, Fault, borrowed_type)
from crank_lang.semantics import origins
from crank_lang.semantics.origins import Origins
from crank_lang.semantics.ownership import owns
from crank_lang.semantics.task_loans import every as every_node
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]

VIEWS = '''import "base:mem"

type Words { text: []u8, count: i32 }
type Plain { left: i32, right: i32 }
type Held { rows: Buffer(u8), words: Words }
enum Token { Empty, Word([]u8), Count(i32) }
enum Shade { Dark, Light }

fn first(words: Words) -> []u8 { return words.text }
fn longer(left: []u8, right: []u8) -> []u8 {
    if left.len + 1 > right.len + 1 { return left }
    return right
}
fn word(token: Token) -> []u8 {
    match token {
        Token.Word(text) { return text }
        Token.Empty { return view("") }
        Token.Count(n) { return view("") }
    }
}
fn total(plain: Plain, shade: Shade) -> i32 {
    match shade {
        Shade.Dark { return plain.left + plain.right }
        Shade.Light { return plain.left - plain.right }
    }
}
fn fill(out: mut []u8, value: u8) {
    for i in 0..out.len { out[i] = value }
}

test "views" {
    mut heap = system_allocator()
    mut bytes = try buffer.fill(mut heap, 4, 1 as u8)
    fill(mut bytes, 2)
    let seen: []u8 = bytes
    let words = Words { text: seen, count: 1 }
    assert_equal(longer(first(words), view("ab")).len, 4)
    assert_equal(word(Token.Word(view("abc"))).len, 3)
    assert_equal(total(Plain { left: 3, right: 1 }, Shade.Light), 2)
}
'''


def compiled(source):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source, encoding="utf-8")
        return checked(path)


def types_of(ir):
    found = set()
    for function in ir.functions.values():
        found.update(p.attrs["type"] for p in function.attrs["params"])
        found.add(function.attrs["return"])
        for node in every_node(function.children):
            if node.attrs.get("resolved") is not None: found.add(node.attrs["resolved"])
    for record in ir.records.values():
        found.update(field.attrs["type"] for field in record.children if field.attrs.get("type") is not None)
    for ty in list(found):
        while getattr(ty, "elem", None) is not None and hasattr(ty.elem, "name"):
            ty = ty.elem
            found.add(ty)
    return found


class OriginRepeatedWorkTest(unittest.TestCase):
    def test_view_value_is_view_record_or_view_enum(self):
        for ir in (compiled(VIEWS), checked(ROOT / "tests/pass/origins.crk")):
            analysis = Origins(ir)
            types = types_of(ir)
            self.assertTrue(any(analysis.view_record(ty) for ty in types) or "Words" not in ir.records)
            for ty in types | {None}:
                with self.subTest(ty=ty):
                    self.assertEqual(analysis.view_value(ty), analysis.view_record(ty) or analysis.view_enum(ty))

    def test_view_predicates_separate_records_and_enums(self):
        ir = compiled(VIEWS)
        analysis = Origins(ir)
        by_name = {ty.name: ty for ty in types_of(ir)}
        self.assertTrue(analysis.view_record(by_name["Words"]) and analysis.view_value(by_name["Words"]))
        self.assertTrue(analysis.view_enum(by_name["Token"]) and analysis.view_value(by_name["Token"]))
        self.assertFalse(analysis.view_record(by_name["Token"]) or analysis.view_enum(by_name["Words"]))
        for name in ("Plain", "Shade"):
            self.assertFalse(analysis.view_value(by_name[name]), name)

    def test_scalar_names_answer_every_operand_question_with_no(self):
        ir = compiled(VIEWS)
        analysis = Origins(ir)
        self.assertEqual(analysis.scalar_names, frozenset((NUMBERS | {"bool"}) - ir.records.keys()))
        self.assertFalse(analysis.scalar_names & ir.records.keys())
        scalars = [ty for ty in types_of(ir) if ty.elem is None and ty.name in analysis.scalar_names]
        self.assertTrue(any(ty.name == "bool" for ty in scalars) and any(ty.name in NUMBERS for ty in scalars))
        for ty in scalars:
            with self.subTest(ty=ty):
                self.assertFalse(ty.name == "slice" or borrowed_type(ty) or analysis.view_value(ty)
                                 or analysis.view_result(ty) or owns(ty, ir.records))
        # A type that only wraps a scalar name is not skipped: E!i32, []u8 and Buffer(u8) have an element.
        self.assertTrue(all(ty.name not in analysis.scalar_names for ty in types_of(ir) if ty.elem is not None))

    def test_intrinsic_sets_are_the_ones_each_call_built(self):
        self.assertEqual(origins.FIRST_ARGUMENT_MUTATORS, (
            BUFFER_MUTATION_INTRINSICS | BYTE_BUILDER_MUTATION_INTRINSICS | (ARENA_INTRINSICS - {"arena", "arena_from_address"})
            | (ALLOCATOR_INTRINSICS - {"system_allocator"}) | {"byte_builder.with_capacity_in", "slab_push", "slab_clear", "bytes_move", "store_little_endian"}))
        for name in ("arena", "arena_from_address", "system_allocator"):
            self.assertNotIn(name, origins.FIRST_ARGUMENT_MUTATORS)
        self.assertEqual(origins.INSPECTING_INTRINSICS, {
            "view", "print", "assert_equal", "clone", "allocator_clone", "write_stdout", "write_stderr", "host_path_open",
            "host_process_pipeline", "host_process_run", "host_process_inherit", "host_process_start", "host_dir_create", "host_dir_change", "host_dir_rename",
            "host_dir_mode", "host_file_write", "host_dir_open", "host_dir_open_file", "host_dir_lock"})

    def test_facts_of_view_returning_functions_are_unchanged(self):
        ir = compiled(VIEWS)
        self.assertEqual(ir.functions["first"].attrs["return_origins"], [0])
        self.assertEqual(ir.functions["longer"].attrs["return_origins"], [0, 1])
        self.assertEqual(ir.functions["word"].attrs["return_origins"], [origins.STATIC, 0])
        self.assertNotIn("return_origins", ir.functions["total"].attrs)
        self.assertEqual(ir.analysis_stats["view_returning_functions"], sum(
            "return_origins" in function.attrs for function in ir.functions.values()))

    def test_diagnostics_beside_the_shortcuts_keep_code_text_position_and_notes(self):
        expected = {
            "field-borrow-call-push-same-buffer.crk": (
                "E172", "Read overlaps an exclusive argument or active mutation", 8, 49,
                "Bind the value with let before the call.", []),
            "bytes-split-once-pinned.crk": (
                "E715", "Cannot mutate storage borrowed by a live view-carrying record", 8, 10,
                "Finish using the record before changing its backing storage.",
                ["Storage input declared here", "Borrower found declared here", "Last explicit use of found in source order"]),
            "borrowed-access-ignored-root.crk": (
                "E172", "Cannot mutate or move source while a read-only view or argument is live", 8, 47,
                "Finish using the view or argument before changing or moving its storage.", ["Storage source declared here"]),
            "borrowed-access-owner-view-return.crk": (
                "E171", "Returned views may originate only from read-only slice or ref parameters; "
                "this path refers to local, owned, or mutable storage", 5, 23,
                "Borrow from a read-only slice or ref parameter, or return an owned value.", ["Storage rows declared here"]),
        }
        for name, wanted in expected.items():
            with self.subTest(name=name):
                with self.assertRaises(Fault) as raised:
                    checked(ROOT / "tests/reject" / name)
                found = raised.exception.diagnostic
                self.assertEqual((found.code, found.message, found.token.line, found.token.col, found.hint,
                                  [text for text, _ in found.notes]), wanted)


if __name__ == "__main__":
    unittest.main()

"""The ownership pass does less per block and per call, with the same verdicts.

A block keeps the deferred and discharged sets it was entered with instead of
copying them, an intrinsic call tests its name without building a set, and a
return asks whether it fails only when a MustConsume type exists. Each case
pins a verdict on one of those paths with its exact message, line and note.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend.frontend import Fault
from crank_lang.semantics import ownership
from tools.checks.conformance import checked

HEAD = '''import "base:mem"

fn consume(data: Buffer(u8)) {}
fn empty(data: []u8) -> bool { return data.len == 0 }

fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let data = try buffer(u8, mut heap, 3)
    let other = try buffer(u8, mut heap, 3)
    mut total: i32 = 0
BODY
    return
}
'''
FIRST = HEAD[:HEAD.index("BODY")].count("\n") + 1  # line of the first BODY statement


def verdict(body):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "program.crk"
        path.write_text(HEAD.replace("BODY", body))
        try:
            checked(path)
        except Fault as fault:
            d = fault.diagnostic
            return (d.code, d.message, d.token.line - FIRST, tuple((text, token.line - FIRST) for text, token in d.notes))
    return None


def watched(body):
    """The verdict, the sets each block was entered with, and whether each block left them in place."""
    entered, restored = [], []
    real = ownership.Ownership.block
    def block(self, statements):
        deferred, discharged = self.deferred, self.discharged
        entered.append((deferred, frozenset(deferred), discharged, frozenset(discharged)))
        real(self, statements)
        restored.append(self.deferred is deferred and self.discharged is discharged)
    with mock.patch.object(ownership.Ownership, "block", block):
        result = verdict(body)
    return result, entered, restored


class DeferredSets(unittest.TestCase):
    def test_a_deferred_owner_is_read_until_its_block_ends(self):
        self.assertIsNone(verdict("    defer consume(move data)\n    if empty(data) { total += 1 }\n    consume(move other)"))

    def test_a_deferred_owner_cannot_be_moved_again(self):
        self.assertEqual(verdict("    defer consume(move data)\n    consume(move data)"),
                         ("E160", "Cannot move 'data'; a deferred call still needs it", 1, ()))

    def test_an_inner_defer_does_not_hold_another_owner(self):
        self.assertIsNone(verdict("    if total > 1 { defer consume(move other) }\n    consume(move data)"))

    def test_an_inner_defer_ends_its_owner_on_that_path_only(self):
        self.assertEqual(verdict(
            "    if total > 1 { defer consume(move other) }\n    consume(move data)\n    if empty(other) { total += 1 }"),
            ("E160", "Use of moved or possibly moved value 'other'", 2, (("'other' moved by a deferred call here", 0),)))

    def test_a_sibling_block_does_not_see_an_earlier_defer(self):
        self.assertIsNone(verdict(
            "    if total > 1 { defer consume(move data) return }\n    if total > 2 { consume(move data) return }\n"
            "    consume(move data)"))

    def test_the_entry_sets_are_never_changed_in_place(self):
        for body in ("    defer consume(move data)\n    if empty(data) { total += 1 }",
                     "    if total > 1 { defer consume(move other) }\n    if total > 2 { defer consume(move data) return }",
                     "    total += 1\n    if total > 1 { total += 2 } else { total += 3 }"):
            result, entered, restored = watched(body)
            self.assertIsNone(result, body)
            self.assertTrue(entered, body)
            for deferred, deferred_then, discharged, discharged_then in entered:
                self.assertEqual(deferred, deferred_then, body)
                self.assertEqual(discharged, discharged_then, body)
            self.assertEqual(restored, [True] * len(entered), body)

    def test_a_refused_program_keeps_the_entry_sets_too(self):
        result, entered, _ = watched("    defer consume(move data)\n    consume(move data)")
        self.assertEqual(result[:2], ("E160", "Cannot move 'data'; a deferred call still needs it"))
        for deferred, deferred_then, discharged, discharged_then in entered:
            self.assertEqual((deferred, discharged), (deferred_then, discharged_then))


class IntrinsicCalls(unittest.TestCase):
    GROW = "    mut grown = try buffer.reserve(u8, mut heap, 2)\n"

    def test_a_mutation_intrinsic_keeps_its_buffer(self):
        self.assertIsNone(verdict(self.GROW + "    try buffer.push(mut grown, 3)\n    if empty(grown) { total += 1 }\n"
                                              "    consume(move grown)"))

    def test_a_mutation_intrinsic_reads_its_buffer(self):
        self.assertEqual(verdict(self.GROW + "    consume(move grown)\n    try buffer.push(mut grown, 3)"),
                         ("E160", "Use of moved or possibly moved value 'grown'", 2, (("'grown' moved here", 1),)))

    def test_a_buffer_is_moved_once_after_a_mutation(self):
        self.assertEqual(verdict(self.GROW + "    try buffer.push(mut grown, 3)\n    consume(move grown)\n    consume(move grown)"),
                         ("E160", "Value 'grown' was already moved", 3, (("'grown' moved here", 2),)))

    def test_no_set_is_built_to_name_an_intrinsic(self):
        class Fixed(frozenset):
            def __or__(self, other): raise AssertionError("a union per call")
            __ror__ = __or__
        with mock.patch.object(ownership, "BUFFER_MUTATION_INTRINSICS", Fixed(ownership.BUFFER_MUTATION_INTRINSICS)), \
                mock.patch.object(ownership, "BYTE_BUILDER_MUTATION_INTRINSICS", Fixed(ownership.BYTE_BUILDER_MUTATION_INTRINSICS)):
            self.assertIsNone(verdict(self.GROW + "    try buffer.push(mut grown, 3)\n    consume(move grown)"))


class FailingReturns(unittest.TestCase):
    def test_a_failing_return_keeps_the_moves_of_its_branch(self):
        self.assertIsNone(verdict(
            "    if total > 1 { consume(move data) fail mem.Error.OutOfMemory }\n    if empty(data) { total += 1 }\n"
            "    consume(move data)"))

    def test_a_move_before_a_plain_branch_still_ends_the_binding(self):
        self.assertEqual(verdict("    if total > 1 { consume(move data) }\n    if total > 2 { fail mem.Error.OutOfMemory }\n"
                                 "    consume(move data)"),
                         ("E160", "Value 'data' was already moved", 2, (("'data' moved here", 0),)))


if __name__ == "__main__":
    unittest.main()

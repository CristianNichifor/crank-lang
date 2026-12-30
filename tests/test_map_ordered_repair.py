"""core/map.crk: the collision tests go through a helper that repeats take_ordered.

take_position in the test section removes an entry by position and always repairs
the index with renumber_moved, so the tests of colliding tags do not depend on a
hash. It repeats the guard and the rotation of take_ordered, so a change to one
that is not made to the other would leave those tests checking the old code.
These checks read each function's own body, and fail when the two differ.
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "core" / "map.crk").read_text(encoding="utf-8")

GUARD = "if gone + 1 < count {"
ROTATE = "for next in gone + 1..count { buffer.swap(mut map.entries, next - 1, next) }"
REPAIR = "renumber_moved(mut map, gone)"


def body(name):
    """The lines of a top-level function, from its header to its closing brace."""
    lines = SOURCE.splitlines()
    starts = [
        at for at, line in enumerate(lines)
        if line.startswith((f"fn {name}(", f"export fn {name}("))
    ]
    if len(starts) != 1:
        raise AssertionError(f"expected one definition of {name}, found {len(starts)}")
    end = lines.index("}", starts[0])
    return [line.strip() for line in lines[starts[0]:end + 1]]


def block_of(title):
    lines = SOURCE.splitlines()
    start = lines.index(f'test "{title}" {{')
    return lines[start:lines.index("}", start) + 1]


class MapOrderedRemovalHelper(unittest.TestCase):
    def test_take_ordered_itself_holds_the_guard_rotation_and_repair(self):
        own = body("take_ordered")
        for line in (GUARD, ROTATE, REPAIR):
            self.assertEqual(own.count(line), 1, line)
        self.assertLess(own.index(GUARD), own.index(ROTATE))
        self.assertLess(own.index(ROTATE), own.index(REPAIR))

    def test_helper_repeats_the_same_guard_and_rotation(self):
        helper = body("take_position")
        for line in (GUARD, ROTATE, REPAIR):
            self.assertEqual(helper.count(line), 1, line)
        self.assertLess(helper.index(GUARD), helper.index(ROTATE))
        self.assertLess(helper.index(ROTATE), helper.index(REPAIR))
        # The helper never takes the whole-index scan.
        self.assertFalse(any("for mut item in map.slots" in line for line in helper))

    def test_both_remove_through_delete_before_rotating(self):
        for name in ("take_ordered", "take_position"):
            lines = body(name)
            removal = [at for at, line in enumerate(lines) if "delete(mut map, hole, gone)" in line]
            self.assertEqual(len(removal), 1, name)
            self.assertLess(removal[0], lines.index(GUARD), name)

    def test_shared_run_test_has_a_removal_that_moves_two(self):
        block = [line.strip() for line in block_of(
            "renumber_moved repairs one run that every entry shares and that wraps")]
        takes = [line for line in block if line.startswith("take_position(")]
        self.assertEqual(takes, [
            "take_position(mut ranks, 3)", "take_position(mut ranks, 0)",
            "take_position(mut ranks, 7)", "take_position(mut ranks, 8)",
        ])
        self.assertIn("assert_equal(index_sound(ranks), false)", block)

    def test_overlapping_runs_test_leaves_an_entry_at_its_first_slot(self):
        block = [line.strip() for line in block_of("renumber_moved repairs two runs that overlap")]
        takes = [line for line in block if line.startswith("take_position(")]
        self.assertEqual(takes[:2], ["take_position(mut ranks, 0)", "take_position(mut ranks, 0)"])


if __name__ == "__main__":
    unittest.main()

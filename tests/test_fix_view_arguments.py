"""crank fix view-arguments: a view(place) argument goes only where a read-only []T parameter already borrows the place."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crank_lang.tooling import source_fixes  # noqa: E402
from crank_lang.tooling.fix_rules import SYNTAX_RULES  # noqa: E402

RULE = "view-arguments"
HEAD = """import "base:mem"
import "core:bytes"

type Holder { items: [4]i32, name: [3]u8 }

fn total(items: []i32) -> i32 {
    mut sum = 0
    for x in items { sum += x }
    return sum
}

fn checked(items: []i32) -> mem.Error!i32 { return total(%s) }

fn held(holder: ref Holder) -> bool { return total(%s) == 16 and bytes.starts_with(%s, "ab") }

fn first(items: []i32) -> []i32 { return items[0..1] }

fn pick(comptime T: Type, items: []T) -> T { return items[0] }

fn raise(items: mut []i32) { items[0] += 1 }

fn apply(items: []i32, f: ref fn([]i32) -> i32) -> i32 { return f(view(items)) }

fn made() -> [2]i32 { return [2]i32 { 4, 5 } }

"""
VIEWS = ("view(items)", "view(holder.items)", "view(holder.name)")
PLAIN = ("items", "holder.items", "holder.name")
MAIN = """fn main() -> mem.Error!void {
    mut values = [4]i32 { 1, 5, 2, 8 }
    mut heap = system_allocator()
    mut grown = try buffer.reserve(i32, mut heap, 4)
    try buffer.push(mut grown, 3)
    let holder = Holder { items: values, name: [3]u8 { 'a', 'b', 'c' } }
    let part: []i32 = view(values)[1..3]
    print(total(%s), total(%s), total(%s), try checked(%s), held(ref holder))
}
"""


class ViewArgumentCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def run_rule(self, text, rule=RULE, name="program.crk"):
        path = self.root / name
        path.write_text(text)
        return source_fixes.FileFix(path, source_fixes.chosen_rules(rule)).run()

    def crank(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], capture_output=True, text=True, timeout=600)

    def untouched(self, body, head=HEAD % PLAIN):
        """The rule finds no place in body and reports none: the view there is not redundant."""
        text = head + "fn main() -> mem.Error!void {\n    mut values = [4]i32 { 1, 5, 2, 8 }\n" + body + "}\n"
        result = self.run_rule(text)
        self.assertEqual((result.text, result.done, result.refused), (text, [], []))
        # Not for want of a program: it compiles, and the emitted C is there to compare.
        evidence = source_fixes.compile_text(self.root / "program.crk", text)
        self.assertIsNone(evidence.fault and (evidence.fault.code, evidence.fault.message))
        self.assertIsInstance(evidence.c[0], list, evidence.c)


class Rewrites(ViewArgumentCase):
    BEFORE = HEAD % VIEWS + MAIN % ("view(values)", "view(grown)", "view(part)", "view(values)")
    AFTER = HEAD % PLAIN + MAIN % ("values", "grown", "part", "values")

    def test_arrays_buffers_slices_and_field_paths(self):
        result = self.run_rule(self.BEFORE)
        self.assertEqual(result.text, self.AFTER)
        self.assertEqual(result.refused, [])
        self.assertEqual(len(result.done), 7)
        again = self.run_rule(self.AFTER)
        self.assertEqual((again.text, again.done, again.refused), (self.AFTER, [], []))

    def test_grouped_places_and_trailing_commas(self):
        before = HEAD % ("view((items))", "view((holder).items,)", "view(\n        holder.name,\n    )")
        after = HEAD % ("(items)", "(holder).items", "holder.name")
        main = MAIN % ("values", "grown", "part", "values")
        result = self.run_rule(before + main)
        self.assertEqual(result.text, after + main)
        self.assertEqual((len(result.done), result.refused), (3, []))

    def test_both_spellings_print_the_same_on_every_backend(self):
        outputs = []
        for name, text in (("before.crk", self.BEFORE), ("after.crk", self.AFTER)):
            path = self.root / name
            path.write_text(text)
            for backend in ("interpreter", "native", "wasm", "direct-wasm"):
                ran = self.crank("run", path, "--backend", backend)
                self.assertEqual(ran.returncode, 0, f"{name} {backend}: {ran.stdout}{ran.stderr}")
                outputs.append(ran.stdout.splitlines()[0])
        self.assertEqual(set(outputs), {"16 3 7 16 true"})

    def test_a_test_block(self):
        text = HEAD % PLAIN + 'test "sum" {\n    let values = [3]i32 { 1, 2, 3 }\n    assert_equal(total(%s), 6)\n}\n'
        result = self.run_rule(text % "view(values)")
        self.assertEqual((result.text, result.refused), (text % "values", []))

    def test_the_rule_is_opt_in(self):
        self.assertNotIn(RULE, SYNTAX_RULES)
        result = self.run_rule(self.BEFORE, rule="syntax")
        for spelling in ("total(view(values))", "total(view(grown))", "total(view(holder.items))"): self.assertIn(spelling, result.text)
        self.assertIn(f"{RULE} ", self.crank("fix", "--list").stdout)

    def test_check_and_diff_write_nothing(self):
        path = self.root / "program.crk"
        path.write_text(self.BEFORE)
        found = self.crank("fix", RULE, path, "--check")
        self.assertEqual(found.returncode, 1, found.stdout + found.stderr)
        self.assertIn(f"{path}:12: {RULE}", found.stdout)
        shown = self.crank("fix", RULE, path, "--diff")
        self.assertEqual(shown.returncode, 0, shown.stdout + shown.stderr)
        self.assertIn("+fn checked(items: []i32) -> mem.Error!i32 { return total(items) }\n", shown.stdout)
        self.assertEqual(path.read_text(), self.BEFORE)
        self.assertEqual(self.crank("fix", RULE, path).returncode, 0)
        self.assertEqual(path.read_text(), self.AFTER)
        self.assertEqual(self.crank("fix", RULE, path, "--check").returncode, 0)


class Kept(ViewArgumentCase):
    def test_a_generic_callee_keeps_the_view_that_gives_its_type(self):
        self.untouched("    print(pick(view(values)), pick(i32, view(values)))\n")

    def test_a_str_needs_its_view(self):
        self.untouched('    let word = "abc"\n    print(bytes.starts_with(view(word), "a"), bytes.starts_with(view("abc"), "a"))\n')

    def test_a_view_that_is_sliced_bound_or_measured(self):
        self.untouched("    let whole: []i32 = view(values)\n    print(total(view(values)[1..3]), view(values).len, whole.len)\n")

    def test_a_callee_that_returns_a_borrow_keeps_its_argument(self):
        self.untouched("    let head = first(view(values))\n    print(head[0])\n")

    def test_a_temporary_or_an_element_is_not_a_named_place(self):
        self.untouched("    let rows = [2][2]i32 { [2]i32 { 1, 2 }, [2]i32 { 3, 4 } }\n    print(total(view(made())), total(view((made()),)), total(view(rows[1])), values[0])\n")

    def test_builtins_and_function_values_are_not_declared_callees(self):
        # apply calls its ref fn parameter with view(items); the checker puts the closure in its place.
        self.untouched("    print(apply(view(values), fn [](items) { return total(items) }))\n    assert_equal(view(values), view(values))\n")

    def test_a_mutable_slice_parameter_is_not_a_place(self):
        self.untouched("    raise(mut values)\n    print(values[0])\n")

    def test_a_comment_inside_the_view_is_reported(self):
        text = HEAD % PLAIN + "fn main() {\n    let values = [4]i32 { 1, 5, 2, 8 }\n    print(total(view( // the whole table\n        values)))\n}\n"
        result = self.run_rule(text)
        self.assertEqual((result.text, result.done), (text, []))
        line = text[:text.index("view( //")].count("\n") + 1
        self.assertEqual([(place.rule, place.line, place.refused) for place in result.refused], [(RULE, line, "a comment would be lost")])

    def test_a_comment_after_a_trailing_comma_stays(self):
        text = HEAD % PLAIN + "fn main() { let values = [2]i32 { 1, 2 } print(total(view(values, // keep\n))) }\n"
        result = self.run_rule(text)
        self.assertEqual((result.text, result.done), (text, []))
        self.assertEqual([place.refused for place in result.refused], ["a comment would be lost"])

    def test_a_file_that_does_not_compile_is_left_alone(self):
        text = HEAD % PLAIN + "fn main() {\n    let values = [4]i32 { 1, 5, 2, 8 }\n    print(total(view(values)), missing())\n}\n"
        result = self.run_rule(text)
        self.assertEqual((result.text, result.done, result.refused), (text, [], []))


class Borrowing(ViewArgumentCase):
    """What the checker enforces is the same for both spellings, so the rewrite cannot relax a loan."""
    CASES = {
        "E172": "fn first(items: []i32) -> []i32 { return items[0..1] }\n\nfn main() {\n    mut values = [3]i32 { 1, 2, 3 }\n"
                "    let head = first(%s)\n    values[0] = 9\n    print(head[0])\n}\n",
        "E171": "fn first(items: []i32) -> []i32 { return items[0..1] }\n\nfn leak() -> []i32 {\n    let values = [3]i32 { 1, 2, 3 }\n"
                "    return first(%s)\n}\n\nfn main() { print(leak()[0]) }\n",
    }

    def test_loans_and_escapes_are_rejected_alike(self):
        for code, text in self.CASES.items():
            for spelling in ("view(values)", "values"):
                with self.subTest(code=code, spelling=spelling):
                    path = self.root / "loan.crk"
                    path.write_text(text % spelling)
                    checked = self.crank("check", path)
                    self.assertNotEqual(checked.returncode, 0)
                    self.assertIn(f"error[{code}]", checked.stdout + checked.stderr)

    def test_a_shared_and_an_exclusive_borrow_of_one_array_conflict_alike(self):
        text = ("fn mix(items: []i32, out: mut []i32) -> i32 {\n    out[0] = items[0]\n    return out[0]\n}\n\n"
                "fn main() {\n    mut values = [3]i32 { 1, 2, 3 }\n    print(mix(%s, mut values))\n}\n")
        codes = []
        for spelling in ("view(values)", "values"):
            path = self.root / "alias.crk"
            path.write_text(text % spelling)
            checked = self.crank("check", path)
            self.assertNotEqual(checked.returncode, 0)
            codes.append([word for word in (checked.stdout + checked.stderr).split() if word.startswith("error[")][:1])
        self.assertEqual(codes[0], codes[1])
        self.assertTrue(codes[0])
        result = self.run_rule(text % "view(values)")
        self.assertEqual(result.done, [])


if __name__ == "__main__":
    unittest.main()

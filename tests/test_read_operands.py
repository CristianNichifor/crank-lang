"""What clone, == and assert_equal refuse, with its help, and the calls that a fault in a generic body names."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

HEAD = '''import "base:mem"
import "core:sort"
type Word { text: Buffer(u8), at: usize }
impl sort.Ordered for Word { fn less(self: ref Word, other: ref Word) -> bool { return self.at < other.at } }
fn first(comptime T: Type, items: mut Buffer(T)) -> T {
    let item = items[0]
    return item
}
fn outer(comptime T: Type, items: mut Buffer(T)) -> T { return first(T, mut items) }
fn twice(comptime T: Type, item: T, out: mut Buffer(T)) {
    buffer.replace(mut out, 0, move item)
    buffer.replace(mut out, 1, move item)
}
fn go(space: mut Allocator, words: mut Buffer(Word), one: Word, own: Buffer(u8), numbers: mut Buffer(i32)) -> mem.Error!void {
    let word = ref words[0]
    let name = "abc"
    let table = [2]u8 { 1, 2 }
'''
LINE = HEAD.count("\n") + 1


class ReadOperandTests(unittest.TestCase):
    def fault(self, statement):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_text(HEAD + statement + "\n}\nfn main() { }\n")
            _, checker, found, _ = compile_path(source)
            if not found:
                with self.assertRaises(Fault) as caught: lower(checker)
                found = [caught.exception.diagnostic]
            return found[0]

    def test_help_for_what_cannot_be_read(self):
        for statement, code, hint in (
                ("let copy = try clone(mut space, name)", "E103", "Write view(name) to copy the bytes of a str."),
                ("let copy = try clone(mut space, table)", "E103", "Write view(table) to copy an array."),
                ("let text = word.text", "E122", "Write view(word.text) to read it in place."),
                ("let text = words[0].text", "E122", "Write view(words[0].text) to read it in place."),
                ("assert_equal(own, name)", "E103", "Write view(name) to read the bytes of a str."),
                ("print(own == name)", "E103", "Write view(name) to read the bytes of a str."),
                ("assert_equal(own, numbers)", "E103", ""),
                ("assert_equal(own, 3)", "E103", ""),
                ("assert_equal([2]u8 { 1, 2 }, [3]u8 { 1, 2, 3 })", "E103", "")):
            with self.subTest(statement=statement):
                found = self.fault(statement)
                self.assertEqual((found.code, found.hint, found.token.line), (code, hint, LINE))

    def test_owners_inside_a_list_are_not_read(self):
        for statement in ("let copy = try clone(mut space, words)", "print(words == words)", "assert_equal(words, words)"):
            with self.subTest(statement=statement): self.assertEqual(self.fault(statement).code, "E122")

    def test_a_fault_in_a_generic_body_names_the_call(self):
        for statement, code, notes in (
                ("sort.unstable(Word, mut words)", "E172", ["This call needs a copy of unstable for Word"]),
                ("let n = first(i32, mut numbers) let w = outer(Word, mut words)", "E122", ["This call needs a copy of first for Word"]),
                ("twice(i32, 3, mut numbers) twice(Word, move one, mut words)", "E160",
                 ["'item' moved here", "This call needs a copy of twice for Word"])):
            with self.subTest(statement=statement):
                found = self.fault(statement)
                self.assertEqual((found.code, [text for text, _ in found.notes]), (code, notes))
                self.assertEqual(found.notes[-1][1].line, LINE)
                self.assertNotEqual(found.token.line, LINE)

    def test_sorting_owners_names_the_sort_that_can(self):
        self.assertIn("sort_by.unstable_owned", self.fault("sort.unstable(Word, mut words)").hint)


if __name__ == "__main__":
    unittest.main()

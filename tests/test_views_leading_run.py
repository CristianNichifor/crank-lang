"""views.leading_run: the run of equal bytes at the start of a slice (SPEC.md, "Views").

The program below carries the two local helpers it stands in for, as they are
written in applications/doc_site/markdown/blocks.crk and
applications/link_check/markdown/links.crk, and checks that the view has their
length on every backend.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIEWS = ROOT / "core" / "views.crk"

PROGRAM = """import "core:views"

// applications/doc_site/markdown/blocks.crk
fn run_length(text: []u8) -> usize {
    mut size: usize = 0
    while size < text.len and text[size] == text[0] { size += 1 }
    return size
}

// applications/link_check/markdown/links.crk
fn run_length_from(page: []u8, from: usize) -> usize {
    mut at = from
    while at < page.len and page[at] == page[from] { at += 1 }
    return at - from
}

fn fence_marks(line: []u8) -> usize {
    if line.len < 3 or (line[0] != '`' and line[0] != '~') { return 0 }
    let marks = views.leading_run(line)
    if marks.len < 3 { return 0 }
    return marks.len
}

test "the view has the length of both local helpers" {
    let page: []u8 = "~~~~ crk\\n---\\n  ## title ##"
    for from in 0..page.len {
        let run = views.leading_run(page[from..])
        assert_equal(run.len, run_length(page[from..]))
        assert_equal(run.len, run_length_from(page, from))
        assert(run.len >= 1)
        assert_equal(run[run.len - 1], page[from])
    }
}

test "an empty slice has an empty run" {
    let page: []u8 = "abc"
    assert_equal(views.leading_run(page[3..]).len, 0)
    assert_equal(views.leading_run("").len, 0)
}

test "a fence is three marks or more" {
    assert_equal(fence_marks("~~~~ crk"), 4)
    assert_equal(fence_marks("```"), 3)
    assert_equal(fence_marks("``code``"), 0)
    assert_equal(fence_marks("--- rule"), 0)
}

test "the run borrows a buffer without allocating" {
    mut heap = system_allocator()
    mut line: Buffer(u8) = try buffer.reserve(mut heap, 8)
    let text: []u8 = "###  x"
    for byte in text { try buffer.push(mut line, byte) }
    let marks = views.leading_run(line)
    assert(marks == "###")
    let whole = view(line)
    assert_equal(views.leading_run(whole[marks.len..]).len, 2)
}
"""


class LeadingRunTests(unittest.TestCase):
    def test_every_backend_agrees_with_the_application_helpers(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "leading-run.crk"
            path.write_text(PROGRAM)
            ran = subprocess.run([sys.executable, ROOT / "crank.py", "test", "--backend", "all", path],
                                 capture_output=True, text=True, timeout=600)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertEqual(ran.stdout.count("4/4 tests passed"), 4, ran.stdout)

    def test_the_helper_takes_no_allocator_and_is_documented(self):
        source = VIEWS.read_text(encoding="utf-8")
        start = source.index("export fn leading_run(")
        body = source[start:source.index("\n}\n", start)]
        self.assertIn("(values: []u8) -> []u8", body)
        for word in ("Allocator", "Arena", "buffer.", "try "):
            self.assertNotIn(word, body)
        self.assertIn("`leading_run(values)`", (ROOT / "SPEC.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

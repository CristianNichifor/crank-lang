"""crank bounds lists each kept element check with its position, kind and missing fact."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]

SOURCE = """module tests.bounds_report

fn count_spaces(source: []u8) -> usize {
    mut pos: usize = 0
    mut count: usize = 0
    while pos < source.len {
        if source[pos] == 32 { count += 1 }
        pos += 1
    }
    return count
}

fn next_byte(source: []u8, at: usize) -> u8 {
    return source[at + 1]
}

fn store(into: mut [4]u8, at: usize) {
    into[at] = 7
}

fn main() {
    let text = [6]u8 {49, 50, 32, 51, 32, 52}
    mut small = [4]u8 {0, 0, 0, 0}
    store(mut small, 1)
    print(count_spaces(text), next_byte(text, 0), small[1])
}
"""

LENT = """module tests.bounds_report

fn swap(items: mut []u8, a: usize, b: usize) {
    let held = items[a]
    items[a] = items[b]
    items[b] = held
}

fn sort3(items: mut []u8, a: usize, b: usize, c: usize) {
    if items[b] < items[a] { swap(mut items, a, b) }
    if items[c] < items[b] { swap(mut items, b, c) }
    if items[b] < items[a] { swap(mut items, a, b) }
}

fn shrinks(items: mut []u8, a: usize) -> u8 {
    if items[a] == 0 { swap(mut items, a, a) }
    items = items[0..1]
    return items[a]
}

fn main() {
    mut small = [4]u8 {3, 2, 1, 0}
    sort3(mut small, 0, 1, 2)
    let last = shrinks(mut small, 0)
    print(small[0], last)
}
"""


class BoundsReportTests(unittest.TestCase):
    def report(self, *options, source=SOURCE):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "program.crk"
            path.write_text(source)
            done = subprocess.run([sys.executable, str(ROOT / "crank.py"), "bounds", str(path), *options],
                                  capture_output=True, text=True, cwd=folder)
        return done

    def test_json_names_the_kept_checks_and_counts_the_removed(self):
        done = self.report("--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual((report["schema"], report["version"]), ("crank.bounds_checks", 1))
        self.assertEqual([(row["file"], row["line"], row["column"], row["kind"]) for row in report["checks"]],
                         [("program.crk", 14, 18, "slice read"), ("program.crk", 18, 9, "array write")])
        self.assertIn("`at + 1 < source.len`", report["checks"][0]["missing"])
        self.assertIn("`at < 4`", report["checks"][1]["missing"])
        self.assertEqual((report["kept"], report["proven"]), (2, 2))  # source[pos] under its guard, small[1]

    def test_text_has_one_line_for_each_check_and_a_total(self):
        done = self.report()
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertEqual(lines[0], "program.crk:14:18: slice read: no guard gives `at + 1 < source.len`"
                                   " on every path here, unwritten since")
        self.assertEqual(lines[-1], "2 bounds checks kept (2 in the emitted C), 2 removed")

    def test_a_mutable_slice_lent_to_calls_keeps_its_facts(self):
        done = self.report("--json", source=LENT)
        self.assertEqual(done.returncode, 0, done.stderr)
        kept = [(row["line"], row["column"]) for row in json.loads(done.stdout)["checks"]]
        # sort3 checks b, a and c once each: the callee cannot change the length its caller sees.
        self.assertEqual([site for site in kept if 9 <= site[0] <= 13], [(10, 13), (10, 24), (11, 13)])
        # A slice the function rebinds has a length that changes: both of its reads stay checked.
        self.assertEqual([site for site in kept if site[0] >= 15], [(16, 13), (18, 17)])

    def test_a_program_with_a_fault_reports_it_and_no_checks(self):
        done = self.report(source="module tests.bounds_report\nfn main() { missing() }\n")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("E101", done.stderr)


if __name__ == "__main__":
    unittest.main()

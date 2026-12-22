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

COPIES = """module tests.bounds_report

fn copy_proven(source: []u8, at: usize) -> u8 {
    if at < source.len {
        let j = at
        return source[j]
    }
    return 0
}

fn copy_stepped(source: []u8, at: usize) -> u8 {
    if at < source.len {
        mut j = at
        j += 1
        return source[j]
    }
    return 0
}

fn original_stepped(source: []u8, at: usize) -> u8 {
    mut i = at
    if i < source.len {
        let j = i
        i += 5
        return source[j] + source[i]
    }
    return 0
}

fn copied_in_a_branch(source: []u8, at: usize) -> u8 {
    mut j: usize = 0
    if at < source.len { j = at }
    return source[j]
}

fn shifted(items: mut []u8) {
    mut i: usize = 1
    while i < items.len {
        let held = items[i]
        mut j = i
        while j > 0 and held < items[j - 1] {
            items[j] = items[j - 1]
            j -= 1
        }
        items[j] = held
        i += 1
    }
}

fn main() {
    mut text = [6]u8 {49, 50, 32, 51, 32, 52}
    shifted(mut text)
    print(copy_proven(text, 1), copy_stepped(text, 1), original_stepped(text, 0), copied_in_a_branch(text, 2))
}
"""

FLOORS = """module tests.bounds_report

fn pairs(items: []u8) -> u8 {
    mut total: u8 = 0
    mut i: usize = 1
    while i < items.len {
        if items[i] < items[i - 1] { total += 1 }
        i += 1
    }
    return total
}

fn first(items: []u8) -> u8 {
    if items.len == 0 { return 0 }
    return items[0]
}

fn second(items: []u8) -> u8 {
    if items.len < 2 { return 0 }
    return items[0] + items[1]
}

fn guarded(items: []u8, at: usize) -> u8 {
    if at > 0 and at < items.len { return items[at - 1] }
    return 0
}

fn sift(items: []u8, root: usize) -> u8 {
    mut child = 2 * root + 1
    if child >= items.len { return 0 }
    if child + 1 < items.len and items[child] < items[child + 1] { child += 1 }
    return items[child]
}

fn unguarded(items: []u8, root: usize, deeper: bool) -> u8 {
    mut child = 2 * root + 1
    if child >= items.len { return 0 }
    if deeper { child += 1 }
    return items[child]
}

fn main() {
    let text = [6]u8 {49, 50, 32, 51, 32, 52}
    print(pairs(text), first(text), second(text), guarded(text, 2), sift(text, 1), unguarded(text, 1, true))
}
"""

BELOW = """module tests.bounds_report

fn below(items: []u8, pivot: u8) -> usize {
    mut i: usize = 0
    mut j = items.len
    while true {
        while i < j and items[i] < pivot { i += 1 }
        while i < j and items[j - 1] >= pivot { j -= 1 }
        if i >= j { break }
        i += 1
        j -= 1
    }
    return i
}

fn raised(items: []u8, pivot: u8) -> usize {
    mut i: usize = 0
    mut j = items.len
    while i < j and items[i] < pivot {
        i += 1
        j += 1
    }
    return i
}

fn under_branch(items: []u8, at: usize) -> u8 {
    mut j = items.len
    if at <= j { return items[at] }
    return 0
}

fn main() {
    let text = [6]u8 {1, 2, 9, 3, 9, 4}
    print(below(text, 5), raised(text[0..2], 0), under_branch(text, 2))
}
"""

# Slices and buffers whose length may change: no main, each test adds its own.
VIEWS = """module tests.bounds_report
import "base:mem"

error Error { include mem.Error, include mem.PopError }

type Box { bytes: Buffer(u8), spare: usize }

fn guarded(box: ref Box, at: usize) -> u8 {
    if at >= box.bytes.len { return 0 }
    return box.bytes[at]
}

fn summed(box: ref Box) -> u32 {
    mut total: u32 = 0
    mut at: usize = 0
    while at < box.bytes.len {
        total += box.bytes[at] as u32
        at += 1
    }
    return total
}

fn both(box: ref Box, at: usize) -> bool {
    return at < box.bytes.len and box.bytes[at] == 5
}

fn named(data: ref Buffer(u8), at: usize) -> u8 {
    if at < data.len { return data[at] }
    return 0
}

fn popped(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    let dropped = try buffer.pop(mut box.bytes)
    return box.bytes[at] + dropped
}

fn shrink(box: mut Box) -> Error!void {
    let dropped = try buffer.pop(mut box.bytes)
    box.spare += dropped as usize
}

fn lent(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    try shrink(mut box)
    return box.bytes[at]
}

fn drained(box: mut Box) -> Error!u32 {
    mut total: u32 = 0
    mut at: usize = 0
    while at < box.bytes.len {
        let dropped = try buffer.pop(mut box.bytes)
        total += box.bytes[at] as u32 + dropped as u32
        at += 1
    }
    return total
}

fn named_popped(data: mut Buffer(u8), at: usize) -> Error!u8 {
    if at < data.len {
        let dropped = try buffer.pop(mut data)
        return data[at] + dropped
    }
    return 0
}

fn filled(count: usize) -> Error!Box {
    mut heap = system_allocator()
    mut bytes = try buffer(u8, mut heap, count)
    mut next: usize = 0
    while next < bytes.len {
        bytes[next] = next as u8 + 4
        next += 1
    }
    return Box { bytes: move bytes, spare: 0 }
}
"""


class BoundsReportTests(unittest.TestCase):
    def test_resolved_windows_source_below_a_short_working_directory(self):
        import ntpath
        from types import SimpleNamespace
        from unittest.mock import patch
        from crank_lang.tooling import bounds_report
        paths = SimpleNamespace(isabs=ntpath.isabs, relpath=ntpath.relpath,
                                realpath=lambda cwd: cwd.replace("RUNNER~1", "runneradmin"))
        host = SimpleNamespace(path=paths, name="nt", sep=ntpath.sep, pardir=ntpath.pardir,
                               getcwd=lambda: r"C:\Users\RUNNER~1\app")
        with patch.object(bounds_report, "os", host):
            self.assertEqual(bounds_report._shown(r"C:\Users\runneradmin\app\program.crk"), "program.crk")
            for outside in (r"C:\Users\runneradmin\other.crk", r"D:\other.crk"):
                self.assertEqual(bounds_report._shown(outside), outside)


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

    def test_a_copied_index_keeps_the_facts_of_its_source(self):
        done = self.report("--json", source=COPIES)
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        # Kept: the copy after its own step, the source after its step, and a copy made in a
        # branch that may not run. Removed: the plain copy, the copy whose source stepped
        # later, and every access of the insertion loop through `mut j = i`.
        self.assertEqual([(row["line"], row["column"]) for row in report["checks"]], [(15, 22), (25, 34), (33, 18)])
        self.assertEqual((report["kept"], report["proven"]), (3, 7))

    def test_the_program_with_copied_indexes_runs_alike_compiled(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "program.crk"
            path.write_text(COPIES)
            for backend in ("interpreter", "native", "direct-wasm"):
                with self.subTest(backend=backend):
                    ran = subprocess.run([sys.executable, str(ROOT / "crank.py"), "run", str(path), "--backend", backend],
                                         capture_output=True, text=True, cwd=folder)
                    self.assertEqual(ran.stdout.splitlines()[:1], ["32 49 84 49"], ran.stdout + ran.stderr)

    def test_floors_and_lengths_above_zero_remove_checks(self):
        done = self.report("--json", source=FLOORS)
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        # Removed: items[i - 1] with i from 1 upwards, items[0] past `len == 0`, items[0] and
        # items[1] past `len < 2`, items[at - 1] under `at > 0`, and the child stepped under
        # `child + 1 < len`. Kept: the child stepped under a guard that says nothing of it.
        self.assertEqual([(row["line"], row["column"]) for row in report["checks"]], [(39, 17)])
        self.assertEqual((report["kept"], report["proven"]), (1, 9))

    def test_the_program_with_floors_runs_alike_compiled(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "program.crk"
            path.write_text(FLOORS)
            for backend in ("interpreter", "native", "direct-wasm"):
                with self.subTest(backend=backend):
                    ran = subprocess.run([sys.executable, str(ROOT / "crank.py"), "run", str(path), "--backend", backend],
                                         capture_output=True, text=True, cwd=folder)
                    self.assertEqual(ran.stdout.splitlines()[:1], ["2 49 99 50 51 32"], ran.stdout + ran.stderr)

    def test_an_index_below_a_bounded_index_is_below_the_length(self):
        done = self.report("--json", source=BELOW)
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        # Removed: items[i] and items[j - 1] under `i < j` with j from the length downwards.
        # Kept: the same read when the loop raises j, and a read under `at <= j`.
        self.assertEqual([(row["line"], row["column"]) for row in report["checks"]], [(19, 26), (28, 30)])
        self.assertEqual((report["kept"], report["proven"]), (2, 2))

    VIEWS_MAIN = """
fn main() -> Error!void {
    mut box = try filled(4)
    print(guarded(box, 1), guarded(box, 9), summed(box), both(box, 1), named(box.bytes, 3))
    print(try popped(mut box, 0), try lent(mut box, 0), try named_popped(mut box.bytes, 0))
}
"""

    def test_a_buffer_keeps_its_facts_until_its_length_may_change(self):
        done = self.report("--json", source=VIEWS + self.VIEWS_MAIN)
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        # Removed: the reads of a field buffer and of a named buffer under their guards.
        # Kept: a read after a pop of the buffer, after the record was lent, in a loop that
        # pops, and of buffers that are lent by name somewhere in their function.
        self.assertEqual([(row["line"], row["column"]) for row in report["checks"]],
                         [(35, 21), (46, 21), (54, 27), (63, 20), (73, 14)])
        self.assertEqual((report["kept"], report["proven"]), (5, 4))
        self.assertIn("since the last use that may change that length", report["checks"][0]["missing"])
        self.assertIn("is lent or has its address taken", report["checks"][1]["missing"])

    def run_views(self, main, backend):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "program.crk"
            path.write_text(VIEWS + main)
            return subprocess.run([sys.executable, str(ROOT / "crank.py"), "run", str(path), "--backend", backend],
                                  capture_output=True, text=True, cwd=folder)

    def test_guarded_buffer_reads_run_alike_compiled(self):
        for backend in ("interpreter", "native"):
            with self.subTest(backend=backend):
                ran = self.run_views(self.VIEWS_MAIN, backend)
                self.assertEqual(ran.stdout.splitlines()[:2], ["5 0 22 true 7", "11 4 9"], ran.stdout + ran.stderr)

    def test_a_read_past_a_shortened_buffer_still_traps(self):
        # Each guard held before the buffer lost its last element; the read after it is outside.
        cases = {"a pop between the guard and the read": ("4", "try popped(mut box, 3)"),
                 "a callee that pops between them": ("4", "try lent(mut box, 3)"),
                 "a pop of the named buffer": ("4", "try named_popped(mut box.bytes, 3)"),
                 "a pop in the loop whose condition is the guard": ("1", "try drained(mut box)")}
        for name, (count, call) in cases.items():
            for backend in ("interpreter", "native"):
                with self.subTest(name, backend=backend):
                    ran = self.run_views(f"""
fn main() -> Error!void {{
    mut box = try filled({count})
    print({call})
}}
""", backend)
                    self.assertNotEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                    self.assertIn("error[R004]", ran.stdout + ran.stderr)

    def test_a_program_with_a_fault_reports_it_and_no_checks(self):
        done = self.report(source="module tests.bounds_report\nfn main() { missing() }\n")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("E101", done.stderr)


if __name__ == "__main__":
    unittest.main()

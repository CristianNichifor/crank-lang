"""Related locations for conflicting and escaping loans in text and JSON."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class LoanDiagnostics(unittest.TestCase):
    def rejected(self, stem, code, line):
        path = ROOT / "tests" / "reject" / (stem + ".crk")
        result = subprocess.run([sys.executable, "crank.py", "check", str(path), "--json"],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertFalse(data["ok"])
        issue, = data["issues"]
        text, = data["diagnostics"]
        self.assertEqual((issue["code"], issue["line"]), (code, line))
        self.assertIn("help: " + issue["hint"], text)
        for note in issue["notes"]:
            self.assertEqual(Path(note["file"]).resolve(), path.resolve())
            self.assertIn(f":{note['line']}:{note['column']}: note: {note['message']}", text)
            source_line = path.read_text().splitlines()[note["line"] - 1]
            token = path.read_text()[note["start"]:note["end"]]
            self.assertTrue(token)
            self.assertTrue(source_line[note["column"] - 1:].startswith(token))
        return issue

    def test_record_write(self):
        issue = self.rejected("stored-view-local-write", "E715", 9)
        self.assertEqual([(n["line"], n["message"]) for n in issue["notes"]], [
            (7, "Storage bytes declared here"), (8, "Borrower c declared here"),
            (10, "Last explicit use of c in source order")])

    def test_reference_field_repairs(self):
        for stem, code, line, column, token, hint, before, after in [
                ("generic-ref-local", "E713", 9, 5, "return", "ref parameter",
                 "fn bad() -> Pick(i32) {\n    let n: i32 = 1", "fn bad(n: ref i32) -> Pick(i32) {"),
                ("map-pairs-local", "E713", 8, 5, "return", "ref parameter",
                 "fn escaped() -> map.Error!map.Pairs(u64) {\n    mut heap = system_allocator()\n"
                 "    let counts = try map.new(u64, mut heap, 0)",
                 "fn escaped(counts: ref map.Map(u64)) -> map.Error!map.Pairs(u64) {"),
                ("generic-ref-change", "E715", 10, 5, "n", "last use of p",
                 "    n = 2\n    print(p.item)", "    print(p.item)\n    n = 2"),
                ("map-pairs-mutation", "E715", 11, 25, "counts", "after the loop",
                 '        try map.set(mut counts, "a", 2)\n        print(pair.value)\n    }',
                 '        print(pair.value)\n    }\n    try map.set(mut counts, "a", 2)')]:
            with self.subTest(stem=stem), tempfile.TemporaryDirectory() as folder:
                issue = self.rejected(stem, code, line)
                self.assertEqual(issue["column"], column)
                self.assertIn(hint, issue["hint"])
                source = (ROOT / "tests" / "reject" / (stem + ".crk")).read_text()
                self.assertEqual(source[issue["start"]:issue["end"]], token)
                self.assertIn(before, source)
                path = Path(folder) / "main.crk"
                path.write_text(source.replace(before, after))
                result = subprocess.run([sys.executable, "crank.py", "check", str(path), "--json"],
                                        cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_back_edge(self):
        issue = self.rejected("view-loop-live", "E172", 8)
        self.assertEqual([n["line"] for n in issue["notes"]], [3, 4, 7])
        self.assertIn("source order", issue["notes"][-1]["message"])

    def test_task_holds_projection(self):
        issue = self.rejected("views-split-mut-local-whole", "E172", 17)
        origin, = issue["notes"]
        self.assertEqual(origin["line"], 16)
        self.assertIn("halves.left lent to task a", origin["message"])
        self.assertIn("task.join(move a)", issue["hint"])

    def test_local_escape(self):
        for stem, code, line, declaration in [
                ("return-local-slice", "E171", 2, 2), ("stored-view-return-local", "E713", 8, 7)]:
            with self.subTest(stem=stem):
                issue = self.rejected(stem, code, line)
                origin, = issue["notes"]
                self.assertEqual(origin["line"], declaration)
                self.assertLess(origin["start"], issue["start"])

    def test_rebound_view(self):
        issue = self.rejected("stored-view-outlive", "E245", 10)
        self.assertEqual(issue["notes"][0]["line"], 7)
        self.assertIn("tmp", issue["hint"])

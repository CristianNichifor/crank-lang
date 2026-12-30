"""Checked JSON fix for a misspelled name (E101), on tiny files without a build."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import crank
from crank_lang.tooling.lsp_server import Server


SOURCE = "fn main() {\n    let total = 1\n    print(totl)\n}\n"


class MisspelledNameFix(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"

    def check(self, source, *args, status=1):
        self.entry.write_bytes(source.encode())
        output = io.StringIO()
        with redirect_stdout(output):
            code = crank.main(["check", str(self.entry), "--json", *args])
        self.assertEqual(code, status, output.getvalue())
        return json.loads(output.getvalue())["issues"]

    def unfixed(self, source, *args):
        issues = self.check(source, *args)
        self.assertEqual(issues[0]["code"], "E101")
        for issue in issues:
            self.assertNotIn("fix", issue)
        return issues[0]

    def test_one_typo_with_a_clean_recheck_has_an_edit(self):
        issue, = self.check(SOURCE)
        self.assertEqual(issue["code"], "E101")
        start = SOURCE.index("totl")
        self.assertEqual(issue["fix"], {
            "title": "Replace with total", "file": str(self.entry),
            "revision": hashlib.sha256(self.entry.read_bytes()).hexdigest(),
            "start": start, "end": start + 4, "expected": "totl", "replacement": "total"})
        self.assertEqual(self.entry.read_text(), SOURCE)
        fix = issue["fix"]
        self.assertEqual(self.check(SOURCE[:fix["start"]] + fix["replacement"] + SOURCE[fix["end"]:], status=0), [])

    def test_crlf_revision_tracks_disk_bytes_and_offsets_use_normalized_text(self):
        source = SOURCE.replace("\n", "\r\n")
        issue, = self.check(source)
        fix = issue["fix"]
        self.assertEqual(fix["revision"], hashlib.sha256(source.encode()).hexdigest())
        self.assertEqual(SOURCE[fix["start"]:fix["end"]], "totl")

    def test_diagnostic_is_unchanged_apart_from_the_edit(self):
        issue, = self.check(SOURCE)
        with patch.object(Server, "analyse_overlay", return_value=None):
            plain = self.unfixed(SOURCE)
        self.assertEqual({key: value for key, value in issue.items() if key != "fix"}, plain)

    def test_second_close_name_has_no_edit(self):
        source = SOURCE.replace("print(totl)", "let totel = 2\n    print(total)\n    print(totel)\n    print(totl)")
        self.unfixed(source)

    def test_distant_suggestion_has_no_edit(self):
        issue = self.unfixed(SOURCE.replace("total", "total_count").replace("totl", "totalcnt"))
        self.assertIn("total_count", json.dumps(issue))

    def test_replacement_that_fails_the_recheck_has_no_edit(self):
        self.unfixed('fn main() {\n    let total = "a"\n    let n: i32 = totl\n    print(n)\n}\n')

    def test_targeted_check_has_no_edit(self):
        self.unfixed(SOURCE, "--target", "native")


if __name__ == "__main__":
    unittest.main()

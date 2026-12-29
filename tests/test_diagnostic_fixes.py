"""Checked JSON fixes on tiny files, without building or running a program."""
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


SOURCE = "type Row { count: i32 }\nfn read(row: Row) -> i32 { return row.coutn }\nfn main() {}\n"


class DiagnosticFixes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name).resolve() / "main.crk"

    def check(self, *args, status=1):
        output = io.StringIO()
        with redirect_stdout(output):
            code = crank.main(["check", str(self.entry), "--json", *args])
        self.assertEqual(code, status, output.getvalue())
        return json.loads(output.getvalue())["issues"]

    def test_exact_unicode_offsets_raw_revision_and_cached_parity(self):
        text = SOURCE.replace("return", 'print("🌿") return')
        raw = text.replace("\n", "\r\n").encode()
        self.entry.write_bytes(raw)
        issue, = self.check()
        self.assertEqual(self.check("--cache", "on"), [issue])
        self.assertEqual(self.entry.read_bytes(), raw)
        fix = issue["fix"]
        start = text.index("coutn")
        self.assertEqual(fix, {"title": "Replace field with count", "file": str(self.entry),
                               "revision": hashlib.sha256(raw).hexdigest(),
                               "start": start, "end": start + 5, "expected": "coutn",
                               "replacement": "count"})
        self.entry.write_text(text[:fix["start"]] + fix["replacement"] + text[fix["end"]:])
        self.assertEqual(self.check(status=0), [])

    def test_edit_can_target_a_different_span_from_the_diagnostic(self):
        source = "fn main() { let x = 1 x = 2 print(x) }"
        self.entry.write_text(source)
        issue, = self.check()
        fix = issue["fix"]
        self.assertEqual((fix["start"], fix["expected"], fix["replacement"]),
                         (source.index("let"), "let", "mut"))
        self.assertNotEqual(issue["start"], fix["start"])

    def test_ambiguous_and_targeted_checks_omit_fix(self):
        self.entry.write_text(SOURCE.replace("count: i32", "count: i32, cout: i32"))
        self.assertNotIn("fix", self.check()[0])
        self.entry.write_text(SOURCE)
        self.assertNotIn("fix", self.check("--target", "native")[0])

    def test_changed_revision_and_unverified_replacement_omit_fix(self):
        actions = Server.code_actions
        for change in ("disk", "replacement", "duplicate"):
            def alter(server, params):
                result = actions(server, params)
                if change == "disk":
                    self.entry.write_text(SOURCE + "\n")
                elif change == "replacement":
                    result[0]["edit"]["changes"][self.entry.as_uri()][0]["newText"] = "missing"
                else:
                    result *= 2
                return result

            self.entry.write_text(SOURCE)
            with self.subTest(change=change), patch.object(Server, "code_actions", alter):
                self.assertNotIn("fix", self.check()[0])

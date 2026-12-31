"""Corpus classification and protocol checks without invoking a compiler."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Parser
from tools.checks import selfhost_inventory as scan


SOURCE = "fn a()->void {}"
TREE = b"OK 1 2 1\nN 2 0 2 0 11 0 0\nN 1 0 0 0 0 0 1\nE 0\n"
FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/selfhost-parser-input.crk"


class InventoryTests(unittest.TestCase):
    def test_ast_and_diagnostic_classification(self):
        for source, output, status in (
            (SOURCE, TREE, "match"),
            (SOURCE, TREE.replace(b" 11 ", b" 10 "), "mismatch"),
            (SOURCE, b"ERR E003 0 0 2 1 1", "depth_limit"),
            (SOURCE, b"ERR E004 0 0 2 1 1", "storage_or_list_limit"),
            ("type Pair {left:i32}", b"ERR E900 0 0 4 1 1", "unsupported"),
            ("type Pair {left:i32}", b"ERR E900 2 0 4 1 1", "mismatch"),
            ("fn broken(x:i32 -> i32 { return x }", b"ERR E002 8 16 18 1 17", "diagnostic_match"),
            ("fn broken(x:i32 -> i32 { return x }", b"ERR E001 8 16 18 1 17", "mismatch"),
        ):
            with self.subTest(output=output):
                self.assertEqual(scan.parser_result(Parser(source), output)["status"], status)

    @patch.object(scan.subprocess, "run")
    def test_excluded_files_still_contribute_to_reproducible_hash(self, run):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            large = folder / "large.crk"
            large.write_bytes(b"a" * (2**20 + 1) + b"x")
            other = folder / "other.crk"
            other.write_bytes(b"// \xff")
            first = scan.inventory([folder, other], None, None)
            self.assertEqual(first, scan.inventory([other, large], None, None))
            self.assertEqual(first["counts"]["parser"], {"non_ascii": 1, "source_limit": 1})
            self.assertEqual(first["files"][0]["sha256"], hashlib.sha256(large.read_bytes()).hexdigest())
            with large.open("ab") as file:
                file.write(b"y")
            self.assertNotEqual(first["corpus_sha256"], scan.inventory([folder], None, None)["corpus_sha256"])
            run.assert_not_called()

    @patch.object(scan.subprocess, "run")
    def test_real_file_is_only_passed_as_stdin_and_failures_are_independent(self, run):
        source = FIXTURE.read_bytes()
        run.side_effect = [subprocess.TimeoutExpired("lexer", 30),
                           subprocess.CompletedProcess([], 0, stdout=b"OK 0 1 0\n")]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = scan.main(["--lexer", __file__, "--parser", __file__, str(FIXTURE)])
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(out.getvalue())["counts"],
                         {"lexer": {"driver_error": 1}, "parser": {"comparison_error": 1}})
        for call in run.call_args_list:
            self.assertEqual(call.args[0], [Path(__file__).resolve()])
            self.assertEqual(call.kwargs["input"], source)

    def test_lossless_stream_includes_trivia_and_eof(self):
        tokens = Parser(" ").lossless
        rows = b"0 0 1 1 1\n8 1 1 1 2\n"
        self.assertEqual(scan.lexer_result(tokens, rows), dict(status="match", tokens=2))
        for bad in (rows.splitlines()[0], rows + rows, rows.replace(b"8 ", b"9 ")):
            self.assertEqual(scan.lexer_result(tokens, bad)["status"], "mismatch")

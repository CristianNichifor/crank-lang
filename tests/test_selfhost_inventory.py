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
            ("enum Code {Ok}", b"ERR E900 0 0 4 1 1", "unsupported"),
            ("enum Code {Ok}", b"ERR E900 2 0 4 1 1", "mismatch"),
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

    def test_supported_fixtures_keep_their_syntax_coverage(self):
        names = []
        for path in scan.FIXTURES:
            frontend = Parser((FIXTURE.parents[2] / path).read_text(encoding="ascii"))
            declarations = frontend.program().children
            self.assertFalse(frontend.diagnostics)
            self.assertTrue(any(node.kind == "fn" for node in declarations))
            module = next((node.value for node in declarations if node.kind == "module"), None)
            names.append(module)
            if module == "inventory.imports":
                self.assertEqual([node.value for node in declarations if node.kind == "import"],
                                 ["shapes.{width,height}", '"core:bytes"', '"core:host"ascore_host'])
            elif module == "inventory.records":
                self.assertEqual([node.value for node in declarations if node.kind == "type"],
                                 ["Sample", "Position"])
                self.assertIn("pub", {token.text for token in frontend.tokens})
            elif module == "inventory.flow":
                self.assertTrue({"if", "else", "while"} <= {token.text for token in frontend.tokens})
        self.assertCountEqual(names, [None, "quantities", "inventory.samples.bytes", "inventory.imports",
                                      "inventory.records", "inventory.flow"])

    def test_first_gap_uses_declaration_start_including_visibility(self):
        source = 'module tools\nimport "core:bytes"\n// note\npub error Fail { Missing }'
        result = scan.parser_result(Parser(source), b"ERR E900 10 41 44 4 1")
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["declaration_index"], 2)
        self.assertEqual(result["header_imports"], 1)

    def test_baseline_requires_all_imports_in_each_prototype(self):
        def simulate(path, lexer, parser):
            source = path.read_text(encoding="ascii")
            frontend = Parser(source)
            tree = frontend.program()
            self.assertFalse(frontend.diagnostics)
            result = dict(status="match")
            if path.as_posix() in scan.PROTOTYPES:
                self.assertEqual(tree.children[0].kind, "module")
                last = [node for node in tree.children if node.kind == "import"][-1]
                following = [t for t in frontend.tokens if t.line > last.token.line]
                target = {0: following[0], -1: last.token, 1: following[1]}[offset]
                index = frontend.lossless.index(target)
                fields = " ".join(map(str, [index, *scan.span(target)]))
                result = scan.parser_result(Parser(source), f"ERR E900 {fields}".encode())
            return dict(path=path.as_posix(), sha256="test", lexer=dict(status="match"), parser=result)

        with contextlib.chdir(FIXTURE.parents[2]), patch.object(scan, "inspect", side_effect=simulate):
            for offset in (0, -1, 1):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = scan.main(["--lexer", __file__, "--parser", __file__, "--baseline"])
                report = json.loads(out.getvalue())
                self.assertEqual(sum(report["unsupported_tokens"].values()), len(scan.PROTOTYPES))
                self.assertEqual(code, int(offset != 0))
                self.assertEqual(len(report["baseline_errors"]), 0 if offset == 0 else len(scan.PROTOTYPES))

        for row in report["files"]:
            if row["path"] in scan.FIXTURES:
                row["parser"] = dict(status="source_limit")
            else:
                row["parser"] = dict(status="unsupported", token="module", declaration_index=0,
                                     header_imports=1, python=None)
        self.assertEqual(len(list(scan.baseline_errors(report))), len(scan.FIXTURES) + len(scan.PROTOTYPES))

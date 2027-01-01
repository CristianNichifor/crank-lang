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
            elif module == "inventory.errors":
                self.assertEqual([node.value for node in declarations if node.kind == "enum"], ["Input", "Load"])
            elif module == "inventory.postfix":
                self.assertTrue({"[", ".", ".."} <= {token.text for token in frontend.tokens})
            elif module == "inventory.results":
                drive, size = [node for node in declarations if node.kind == "fn"]
                self.assertEqual(drive.attrs["using"], "IO")
                self.assertEqual(str(drive.attrs["return"]), "Error!void")
                self.assertEqual(str(size.attrs["return"]), "io.Error!u32")
            elif module == "inventory.generics":
                tree = next(node for node in declarations if node.value == "Tree")
                self.assertEqual([str(field.attrs["type"]) for field in tree.children],
                                 ["owned_list.List(Node)", "owned_list.List(usize)"])
            elif module == "inventory.exports":
                getter = next(node for node in declarations if node.value == "getter")
                self.assertTrue(getter.attrs["export"])
                self.assertTrue(getter.attrs["params"][0].attrs["readonly"])
            elif module == "inventory.mutation":
                at, total, loop, _ = declarations[-1].children
                self.assertTrue(at.attrs["mutable"] and total.attrs["mutable"])
                self.assertEqual([stmt.value for stmt in loop.attrs["body"]], ["=", "+="])
            elif module == "inventory.slices":
                prefix, overwrite = declarations[1:]
                self.assertEqual(str(prefix.attrs["return"]), "[]u8")
                output, data = overwrite.attrs["params"]
                self.assertTrue(output.attrs["mutable"])
                self.assertFalse(data.attrs["mutable"])
                self.assertEqual(output.attrs["type"], data.attrs["type"])
            elif module == "inventory.calls":
                read_size = next(node for node in declarations if node.value == "read_size")
                attempt = read_size.children[1].children[0]
                self.assertEqual(attempt.value, "try")
                callee, argument = attempt.children[0].children
                self.assertEqual((callee.children[0].value, callee.value, argument.value),
                                 ("io", "read_all", "mut"))
            elif module == "inventory.casts":
                body = declarations[-1].children
                self.assertEqual([stmt.children[0].kind for stmt in body[1:3]], ["cast", "cast"])
                self.assertEqual(body[-1].children[0].value, "|")
            elif module == "inventory.loops":
                loops = [n for fn in declarations for n in fn.children if n.kind == "for"]
                self.assertEqual([len(loop.children) for loop in loops], [1, 2])
            elif module == "inventory.patterns":
                self.assertIn("literal_match", declarations[-1].children[0].attrs)
                self.assertIn("..=", "".join(token.text for token in frontend.tokens))
        self.assertCountEqual(names, [None, "quantities", "inventory.samples.bytes", "inventory.imports",
                                      "inventory.records", "inventory.flow", "inventory.errors",
                                      "inventory.postfix", "inventory.results", "inventory.generics",
                                      "inventory.exports", "inventory.mutation", "inventory.slices",
                                      "inventory.calls", "inventory.casts", "inventory.loops",
                                      "inventory.patterns"])

    def test_first_gap_uses_declaration_start_including_visibility(self):
        source = 'module tools\nimport "core:bytes"\n// note\npub enum Fail { Missing }'
        result = scan.parser_result(Parser(source), b"ERR E900 10 41 44 4 1")
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["declaration_index"], 2)
        self.assertEqual(result["header_imports"], 1)

    def test_full_source_rejection_and_prefix_comparison_are_independent(self):
        def simulate(executable, data, check):
            if executable == "lexer":
                return dict(status="match")
            if data in prefixes:
                seen.append(data)
                return dict(status=prefix_status)
            if data in errors:
                return check(errors[data])
            return dict(status="match")

        errors, prefixes = {}, set()
        with contextlib.chdir(FIXTURE.parents[2]), patch.object(scan, "compare", side_effect=simulate):
            for path, (_, name, sequence) in scan.PARTIAL.items():
                data = Path(path).read_bytes()
                frontend = Parser(data.decode("ascii"))
                items = dict(declarations=[], constants={}, aliases={})
                frontend.program(item_docs=items)
                start = next(t for t, _, value in items["declarations"] if value == name)
                prefixes.add(data[:start.start])
                position = scan.first_gap_span(frontend.tokens, start.start, sequence)
                self.assertIsNotNone(position)
                index = next(i for i, t in enumerate(frontend.lossless) if t.start == position[0])
                fields = " ".join(map(str, [index, *position]))
                errors[data] = f"ERR E900 {fields}".encode()
            for prefix_status in ("match", "mismatch"):
                seen = []
                paths = list(map(Path, [*scan.FIXTURES, *scan.DRIVERS, *scan.PARTIAL]))
                report = scan.inventory(paths, "lexer", "parser", baseline=True)
                self.assertCountEqual(seen, prefixes)
                self.assertEqual(report["counts"]["parser"],
                                 {"match": len(scan.FIXTURES) + len(scan.DRIVERS),
                                  "unsupported": len(scan.PARTIAL)})
                for row in report["files"]:
                    if row["path"] in scan.PARTIAL:
                        expected = len(scan.PARTIAL[row["path"]][0]) if prefix_status == "match" else 0
                        self.assertEqual(row["prefix"]["verified_after_imports"], expected)
                        self.assertEqual(row["parser"]["status"], "unsupported")
                    else:
                        self.assertNotIn("prefix", row)
                self.assertEqual(len(list(scan.baseline_errors(report))),
                                 0 if prefix_status == "match" else len(scan.PARTIAL))

    def test_full_drivers_cannot_regress_to_matching_prefixes(self):
        rows = [dict(path=path, lexer=dict(status="match"),
                     parser=dict(status="unsupported", token="for"),
                     prefix=dict(parser=dict(status="match"))) for path in scan.DRIVERS]
        failures = list(scan.baseline_errors(dict(files=rows)))
        for path in scan.DRIVERS:
            self.assertIn(f"{path}: expected parser match, got unsupported", failures)

    def test_constructor_gap_distinguishes_the_type_argument_and_ignores_trivia(self):
        source = "push(Node, mut nodes, Node // constructor\n { value: n })"
        frontend = Parser(source)
        position = scan.first_gap_span(frontend.tokens, 0, ("Node", "{"))
        self.assertEqual(position[0], source.rindex("Node"))
        self.assertIsNone(scan.first_gap_span(frontend.tokens, position[1], ("Node", "{")))

    def test_diagnostic_at_second_occurrence_cannot_mask_skipped_field(self):
        source = ("module example\nimport list.{List}\n"
                  "type Pair { first: [4]i32, second: [4]i32 }")
        frontend = Parser(source)
        target = next(t for t in frontend.tokens if t.start == source.rindex("["))
        fields = " ".join(map(str, [frontend.lossless.index(target), *scan.span(target)]))
        result = scan.parser_result(frontend, f"ERR E900 {fields}".encode())
        self.assertEqual(result["blocked"]["name"], "Pair")
        self.assertTrue(result["blocked"]["repeated"])

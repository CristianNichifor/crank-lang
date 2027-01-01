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
            elif module == "inventory.failure":
                failure = declarations[-1].children[0].attrs["body"][0]
                self.assertEqual(failure.token.text, "fail")
            elif module == "inventory.construction":
                record = declarations[-1].children[0].children[0]
                self.assertEqual(record.attrs["fields"]["item"].kind, "record")
            elif module == "inventory.recovery":
                body = declarations[-1].children
                self.assertEqual(body[0].kind, "destructure")
                self.assertTrue(any("catch_handler" in node.attrs for node in body))
            elif module == "inventory.arrays":
                self.assertEqual([str(node.attrs["return"]) for node in declarations if node.kind == "fn"],
                                 ["Box", "[2]u8", "[0]u8"])
        self.assertCountEqual(names, [None, "quantities", "inventory.samples.bytes", "inventory.imports",
                                      "inventory.records", "inventory.flow", "inventory.errors",
                                      "inventory.postfix", "inventory.results", "inventory.generics",
                                      "inventory.exports", "inventory.mutation", "inventory.slices",
                                      "inventory.calls", "inventory.casts", "inventory.loops",
                                      "inventory.patterns", "inventory.failure", "inventory.construction",
                                      "inventory.recovery", "inventory.arrays"])

    def test_first_gap_uses_declaration_start_including_visibility(self):
        source = 'module tools\nimport "core:bytes"\n// note\npub enum Fail { Missing }'
        result = scan.parser_result(Parser(source), b"ERR E900 10 41 44 4 1")
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["declaration_index"], 2)
        self.assertEqual(result["header_imports"], 1)

    def test_baseline_requires_complete_files_at_both_stages(self):
        rows = [dict(path=path, parser=dict(status="match"), lexer=dict(status="match"))
                for path in (*scan.FIXTURES, *scan.PROTOTYPES, *scan.EXAMPLES, "selfhost/new.crk")
                if path != scan.AGGREGATES]
        aggregate = self.aggregate_row()
        report = dict(files=[*rows, aggregate])
        self.assertEqual(list(scan.baseline_errors(report)), [])
        for row in rows:
            for stage in ("parser", "lexer"):
                with self.subTest(path=row["path"], stage=stage):
                    row[stage] = dict(status="unsupported")
                    failures = list(scan.baseline_errors(report))
                    self.assertEqual(len(failures), 1)
                    self.assertIn(row["path"], failures[0])
                    row[stage] = dict(status="match")
        report["files"] = [row for row in report["files"] if row["path"] not in scan.PROTOTYPES]
        self.assertEqual(len(list(scan.baseline_errors(report))), 4)

    def aggregate_row(self):
        data = (FIXTURE.parents[2] / scan.AGGREGATES).read_bytes()

        def simulate(executable, chunk, check):
            if executable == "lexer":
                return dict(status="match")
            frontend = Parser(chunk.decode("ascii"))
            if chunk == data:
                index = next(i for i, t in enumerate(frontend.lossless) if t.text == "enum")
                fields = " ".join(map(str, [index, *scan.span(frontend.lossless[index])]))
                return check(f"ERR E900 {fields}".encode())
            tree = frontend.program()
            self.assertFalse(frontend.diagnostics)
            return dict(status="match", verified_after_imports=sum(n.kind != "module" for n in tree.children))

        with contextlib.chdir(FIXTURE.parents[2]), patch.object(scan, "compare", side_effect=simulate):
            report = scan.inventory([Path(scan.AGGREGATES)], "lexer", "parser", baseline=True)
        self.assertEqual(report["counts"]["parser"], {"unsupported": 1})
        return report["files"][0]

    def test_aggregate_sections_never_replace_the_whole_file_diagnostic(self):
        row = self.aggregate_row()
        sections = row["sections"]
        data = (FIXTURE.parents[2] / scan.AGGREGATES).read_bytes()
        self.assertEqual([data[s["end"]:].splitlines()[0].split()[0] for s in sections],
                         [b"enum", b"fn", b"impl"])

        def errors():
            return [e for e in scan.baseline_errors(dict(files=[row])) if e.startswith(scan.AGGREGATES)]

        self.assertFalse(errors())
        row["parser"]["worker"]["span"][0] += 1
        self.assertTrue(errors())
        row["parser"]["worker"]["span"][0] -= 1
        sections[1]["parser"]["status"] = "mismatch"
        self.assertTrue(errors())

    def test_arena_counts_only_for_whole_tree_matches(self):
        source = "module x\n" + SOURCE
        output = (b"OK 2 3 2\nN 12 0 2 0 0 0 0\nN 2 4 6 0 11 0 0\n"
                  b"N 1 0 0 0 0 0 2\nE 0\nE 1\n")
        with patch.dict(scan.LIMITS, nodes=3, edges=2):
            self.assertEqual(scan.parser_result(Parser(source), output),
                             dict(status="match", nodes=3, edges=2, verified_after_imports=1))
        for limits in (dict(nodes=2), dict(edges=1)):
            with patch.dict(scan.LIMITS, limits):
                result = scan.parser_result(Parser(source), output)
                self.assertEqual(result["status"], "mismatch")
                self.assertNotIn("verified_after_imports", result)
        result = scan.parser_result(Parser(source), b"ERR E900 4 9 11 2 1")
        self.assertEqual(result["status"], "unsupported")
        self.assertNotIn("verified_after_imports", result)

    def test_diagnostic_at_second_occurrence_cannot_mask_skipped_field(self):
        source = ("module example\nimport list.{List}\n"
                  "type Pair { first: ref i32, second: ref i32 }")
        frontend = Parser(source)
        target = next(t for t in frontend.tokens if t.start == source.rindex("ref"))
        fields = " ".join(map(str, [frontend.lossless.index(target), *scan.span(target)]))
        result = scan.parser_result(frontend, f"ERR E900 {fields}".encode())
        self.assertEqual(result["blocked"]["name"], "Pair")
        self.assertTrue(result["blocked"]["repeated"])

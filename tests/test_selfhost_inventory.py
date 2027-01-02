"""Corpus classification and protocol checks without invoking a compiler."""
import contextlib
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Parser
from crank_lang.frontend.modules import parse_import, resolve_import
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
            ('extern "C" fn probe() -> i32;', b"ERR E900 0 0 6 1 1", "unsupported"),
            ('extern "C" fn probe() -> i32;', b"ERR E900 2 0 6 1 1", "mismatch"),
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
            self.assertEqual(first["counts"]["parser"], {"invalid_utf8": 1, "source_limit": 1})
            self.assertEqual(first["files"][0]["sha256"], hashlib.sha256(large.read_bytes()).hexdigest())
            with large.open("ab") as file:
                file.write(b"y")
            self.assertNotEqual(first["corpus_sha256"], scan.inventory([folder], None, None)["corpus_sha256"])
            run.assert_not_called()

    @patch.object(scan.subprocess, "run")
    def test_utf8_comment_preserves_bytes_and_scalar_columns(self, run):
        source = ("//é🙂\n" + SOURCE).encode("utf-8")
        tokens = (b"1 0 8 1 1\n2 8 9 1 5\n5 9 11 2 1\n0 11 12 2 3\n5 12 13 2 4\n"
                  b"6 13 14 2 5\n6 14 15 2 6\n6 15 17 2 7\n5 17 21 2 9\n0 21 22 2 13\n"
                  b"6 22 23 2 14\n6 23 24 2 15\n8 24 24 2 16\n")
        tree = b"OK 1 2 1\nN 2 2 4 0 11 0 0\nN 1 2 2 0 0 0 1\nE 0\n"
        run.side_effect = [subprocess.CompletedProcess([], 0, stdout=data) for data in (tokens, tree)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "comments.crk"
            path.write_bytes(source)
            row = scan.inspect(path, "lexer", "parser")
        self.assertEqual(row["sha256"], hashlib.sha256(source).hexdigest())
        self.assertEqual([call.kwargs["input"] for call in run.call_args_list], [source, source])
        self.assertEqual(row["lexer"], dict(status="match", tokens=13))
        self.assertEqual(row["parser"]["status"], "match")

    @patch.object(scan.subprocess, "run")
    def test_utf8_quotes_and_digits_preserve_diagnostic_spans(self, run):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quoted.crk"
            for text, tokens, error in (
                ("1٣", b"3 0 1 1 1\n7 1 3 1 2\n8 3 3 1 3\n", b"ERR E001 1 1 3 1 2"),
                ('"🙂"', b"4 0 6 1 1\n8 6 6 1 4\n", b"ERR E002 0 0 6 1 1"),
                ("'é'", b"7 0 4 1 1\n8 4 4 1 4\n", b"ERR E001 0 0 4 1 1"),
            ):
                run.side_effect = [subprocess.CompletedProcess([], 0, stdout=data) for data in (tokens, error)]
                path.write_bytes(text.encode("utf-8"))
                row = scan.inspect(path, "lexer", "parser")
                self.assertEqual(row["lexer"], dict(status="match", tokens=len(tokens.splitlines())))
                self.assertEqual(row["parser"]["status"], "diagnostic_match")
                self.assertEqual(run.call_args.kwargs["input"], text.encode("utf-8"))

    @patch.object(scan.subprocess, "run")
    def test_non_ascii_in_prefixed_numbers_stays_excluded(self, run):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "code.crk"
            for text in ('0x٣', '0B１', '0x1é', '0b_५'):
                path.write_bytes(text.encode("utf-8"))
                row = scan.inspect(path, "lexer", "parser")
                for stage in ("lexer", "parser"):
                    self.assertEqual(row[stage]["status"], "non_ascii")
            run.assert_not_called()

    def test_diagnostics_and_blocked_declarations_use_byte_offsets(self):
        broken = "//é🙂\nfn broken(x:i32 -> i32 { return x }"
        result = scan.parser_result(Parser(broken), b"ERR E002 10 25 27 2 17")
        self.assertEqual(result["status"], "diagnostic_match")
        wrong = scan.parser_result(Parser(broken), b"ERR E002 10 21 23 2 17")
        self.assertEqual(wrong["status"], "mismatch")
        source = '//é🙂\nmodule x\nimport "core:bytes"\ntype Pair { first: ref i32, second: ref i32 }'
        result = scan.parser_result(Parser(source), b"ERR E900 27 74 77 4 37")
        self.assertEqual(result["blocked"]["start"], 38)
        self.assertTrue(result["blocked"]["repeated"])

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
            elif module == "inventory.variants":
                _, enum, derived, value, _ = declarations
                self.assertEqual([v.value for v in enum.children], ["Missing", "Sample", "Invalid"])
                self.assertIn("from_fields", derived.attrs)
                match = value.children[0]
                self.assertEqual([arm.value for arm in match.attrs["arms"]], ["Missing", "Sample"])
                self.assertTrue(match.attrs["wildcard"])
        self.assertCountEqual(names, [None, "quantities", "inventory.samples.bytes", "inventory.imports",
                                      "inventory.records", "inventory.flow", "inventory.errors",
                                      "inventory.postfix", "inventory.results", "inventory.generics",
                                      "inventory.exports", "inventory.mutation", "inventory.slices",
                                      "inventory.calls", "inventory.casts", "inventory.loops",
                                      "inventory.patterns", "inventory.failure", "inventory.construction",
                                      "inventory.recovery", "inventory.arrays", "inventory.variants"])

    def test_first_gap_uses_declaration_start_including_visibility(self):
        source = 'module tools\nimport "core:bytes"\n// note\npub type Holder { item: ref dyn Show }'
        result = scan.parser_result(Parser(source), b"ERR E900 10 41 44 4 1")
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["declaration_index"], 2)
        self.assertEqual(result["header_imports"], 1)

    def test_baseline_requires_complete_files_at_both_stages(self):
        rows = [dict(path=path, parser=dict(status="match"), lexer=dict(status="match"))
                for path in (*scan.FIXTURES, *scan.PROTOTYPES, *scan.EXAMPLES, "selfhost/new.crk")]
        report = dict(files=rows)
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
        self.assertEqual(len(list(scan.baseline_errors(report))), len(scan.PROTOTYPES))

    def test_explicit_imports_match_the_pinned_native_dependency_sets(self):
        root = FIXTURE.parents[2]

        def imports(path):
            parser = Parser((root / path).read_text(encoding="utf-8"))
            program = parser.program()
            self.assertFalse(parser.diagnostics, path)
            for item in program.children:
                if item.kind == "import":
                    name, _, _ = parse_import(item)
                    source = resolve_import(root / path, name, target="native", token=item.token)
                    yield source.relative_to(root).as_posix()

        files = (path.relative_to(root).as_posix() for path in (root / "selfhost").rglob("*.crk"))
        self.assertCountEqual(files, scan.PROTOTYPES)
        prototypes = set(scan.PROTOTYPES)
        direct = {dep for path in prototypes for dep in imports(path)} - prototypes
        self.assertCountEqual(direct, scan.DIRECT_IMPORTS)
        visited = set(prototypes)
        pending = direct.copy()
        while pending:
            path = pending.pop()
            visited.add(path)
            pending.update(set(imports(path)) - visited)
        self.assertCountEqual(visited - prototypes - direct, scan.INDIRECT_IMPORTS)
        self.assertTrue((visited - prototypes).issubset(scan.EXAMPLES))

    def test_hosted_paths_trigger_inventory_checks(self):
        from tools.checks.selfhost_diagnostics import paths
        from tools.checks.selfhost_semantic_cases import CASES

        workflow = (FIXTURE.parents[2] / ".github/workflows/selfhost-inventory.yml").read_text()
        filters = workflow.split("    paths:\n", 1)[1].split("permissions:", 1)[0]
        patterns = [line.strip().removeprefix("- ") for line in filters.splitlines()]
        rejects = [path.as_posix() for path in paths(False)]
        for path in (*scan.FIXTURES, *scan.PROTOTYPES, *scan.EXAMPLES, *rejects, *CASES):
            self.assertTrue(any(PurePosixPath(path).match(pattern) for pattern in patterns), path)

    def test_top_level_examples_match_the_pinned_inventory(self):
        root = FIXTURE.parents[2]
        files = sorted((root / "examples").glob("*.crk"), key=lambda path: path.stem)
        paths = [path.relative_to(root).as_posix() for path in files if path.is_file()]
        self.assertEqual(list(scan.TOP_LEVEL_EXAMPLES), paths)
        self.assertEqual([path for path in scan.EXAMPLES if Path(path).parent == Path("examples")], paths)

    def test_compiler_applications_match_the_pinned_inventory(self):
        root = FIXTURE.parents[2]
        for folder, pinned in (("examples/compiler-workload", scan.COMPILER_WORKLOAD),
                               ("applications/type_checker", scan.TYPE_CHECKER)):
            with self.subTest(folder=folder):
                files = sorted(path.relative_to(root).as_posix()
                               for path in (root / folder).rglob("*.crk") if path.is_file())
                self.assertEqual(list(pinned), files)
                self.assertEqual([path for path in scan.EXAMPLES if path.startswith(folder + "/")], files)

    def test_examples_are_checked_as_complete_files(self):
        for name in ("fixed_buffers", "key_error", "option", "search", "mem", "owned_list", "io", "json",
                     "number", "io_source", "io_sink", "watch", "sync", "path"):
            self.assertIn(f"core/{name}.crk", scan.EXAMPLES)
        for name in ("generic-data-bounds", "trait-call-on-ref", "traits-concrete-associated",
                     "catch-owned-values", "task-error-void", "const-alias", "text-str-bytes", "str-bytes-view", "byte-escapes",
                     "string-literal-bytes", "path", "grapheme", "unicode", "config-detail",
                     "distinct-generic", "new-value-before-mut", "distinct-types/ids", "distinct-types/main",
                     "field-alignment", "field-alignment-heap", "key-policy", "key-policy-qualified",
                     "map-set-owning", "module-errors", "checker-tagged-ids"):
            self.assertIn(f"tests/pass/{name}.crk", scan.EXAMPLES)
        with contextlib.chdir(FIXTURE.parents[2]), patch.object(scan, "compare") as compare:
            compare.return_value = dict(status="match")
            lexer, parser = Path(__file__).resolve(), FIXTURE.resolve()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(scan.main(["--lexer", str(lexer), "--parser", str(parser), "--baseline"]), 0)
            report = json.loads(output.getvalue())
            paths = [row["path"] for row in report["files"]]
            self.assertTrue(set(scan.EXAMPLES).issubset(paths))
            self.assertEqual([(call.args[0], call.args[1]) for call in compare.call_args_list],
                             [(stage, Path(path).read_bytes()) for path in paths
                              for stage in (lexer, parser)])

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

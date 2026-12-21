"""crank test --docs: which blocks are examples, what each must do, and the repository's own."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.tooling import doc_tests

FENCE = "```"
PASSING = f"""# Title

{FENCE}crk test
fn main() {{
    print("hi", 1 + 2)
}}
{FENCE}

{FENCE}text
hi 3
{FENCE}

{FENCE}crk test
fn main() {{
    print("a") // output: a
    // output: b
    print("b")
}}
{FENCE}

{FENCE}crk test no-run
fn zero() -> i32 {{ return 0 }}
fn main() {{ print(1 / zero()) }}
{FENCE}

{FENCE}crk test
fn twice(x: i32) -> i32 {{ return x * 2 }}
test "twice" {{ assert(twice(2) == 4) }}
{FENCE}

{FENCE}crk
this is a fragment, not an example
{FENCE}
"""
MODULE = f"""/// Doubles a number.
///
/// {FENCE}crk test
/// fn main() {{ print(2 * 21) }}
/// {FENCE}
/// {FENCE}text
/// 42
/// {FENCE}
fn twice(x: i32) -> i32 {{ return x * 2 }}

// {FENCE}crk test
// not a doc comment
// {FENCE}
"""


def crank_docs(path, *options):
    run = subprocess.run([sys.executable, ROOT / "crank", "test", path, "--docs", *options], capture_output=True, text=True, timeout=120)
    return run.returncode, run.stdout + run.stderr


class DocTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def document(self, text, name="doc.md"):
        path = self.folder / name
        path.write_text(text)
        return path

    def test_examples_and_what_each_does(self):
        found = doc_tests.examples(self.document(PASSING))
        self.assertEqual([(e.line, e.actions, e.expected) for e in found],
                         [(4, ("run",), "hi 3"), (14, ("run",), "a\nb"), (22, ("check",), None), (27, ("test",), None)])

    def test_doc_comments_of_a_module(self):
        found = doc_tests.examples(self.document(MODULE, "module.crk"))
        self.assertEqual([(e.line, e.source, e.expected) for e in found], [(4, "fn main() { print(2 * 21) }\n", "42")])

    def test_checked_items_use_visible_symbols_and_folded_constants(self):
        self.document('pub type Ticket { cents: i32, private hidden: i32 }\n'
                      'pub const LIMIT: i32 = 6\n'
                      'pub const LABEL: str = "caf\u00e9"\n'
                      'const SECRET: i32 = 9\n', 'prices.crk')
        source = (
            'import prices.{Ticket, LIMIT, LABEL}\n'
            'const MAX: i32 = LIMIT + 2\n'
            'type Price = Ticket\n'
            '/// caf\u00e9 [Price.cents] [Ticket] {MAX} {LABEL}\n'
            '/// [Guide](guide.md) [Guide][url] `[ignored] {ignored}` \\[literal] \\{literal}\n'
            '/// [url]: guide.md\n'
            '/// ```crk\n'
            '/// [ignored] {ignored}\n'
            '/// ```\n'
            '/// ```crk test no-run\n'
            '/// fn zero() -> i32 { return 0 }\n'
            '/// fn main() { print(1 / zero()) }\n'
            '/// ```\n'
            'pub\n'
            'fn item() {}\n'
        ).replace('\n', '\r\n').encode()
        path = self.folder / 'api.crk'
        path.write_bytes(source)

        status, text = crank_docs(path, '--check-items', '--json')
        self.assertEqual(status, 0, text)
        result = json.loads(text)
        self.assertEqual(result['diagnostics'], [])
        self.assertEqual(result['passed'], 1)
        self.assertEqual(result['examples'][0]['actions'], ['check'])
        item, = result['items']
        self.assertEqual((item['kind'], item['name'], item['line']), ('fn', 'item', 14))
        first, second, maximum, label = item['mentions']
        self.assertEqual((first['symbol'], second['symbol']), ('Price.cents', 'Ticket'))
        self.assertEqual((first['line'], first['column'], first['byte_offset']),
                         (4, 10, source.index(b'[Price.cents]')))
        self.assertEqual((maximum['rendered'], label['rendered']), ('8', '"caf\u00e9"'))

    def test_checked_items_report_attachment_visibility_and_substitution_errors(self):
        self.document('pub type Ticket { private hidden: i32 }\n'
                      'const SECRET: i32 = 9\n', 'prices.crk')
        path = self.document(
            'import prices.{Ticket}\n'
            'const TABLE: [2]i32 = [2]i32 { 4, 5 }\n'
            '// [ignored] {ignored}\n'
            '/// [Missing] [Ticket.hidden] {SECRET} {TABLE} {1 + 1}\n'
            'fn item() {}\n'
            '/// Detached\n'
            '\n'
            'fn another() {\n'
            '    /// Local\n'
            '    let value = 2\n'
            '}\n'
            '/// Dangling\n', 'api.crk')
        status, text = crank_docs(path, '--check-items', '--json')
        self.assertEqual(status, 1, text)
        diagnostics = json.loads(text)['diagnostics']
        self.assertEqual([(fault['line'], fault['code']) for fault in diagnostics],
                         [(4, 'E821'), (4, 'E821'), (4, 'E822'), (4, 'E822'), (4, 'E822'),
                          (6, 'E820'), (9, 'E820'), (12, 'E820')])
        self.assertEqual(crank_docs(path), (0, "0/0 doc examples passed\n"))

    def test_checked_item_resolution_reads_current_imports(self):
        declaration = self.document('pub type Price { cents: i32 }\n', 'prices.crk')
        path = self.document('import prices.{Price}\n/// [Price.cents]\nfn item() {}\n', 'api.crk')
        self.assertEqual(crank_docs(path, '--check-items')[0], 0)
        declaration.write_text('pub type Price { amount: i32 }\n')
        status, text = crank_docs(path, '--check-items')
        self.assertEqual(status, 1, text)
        self.assertIn('error[E821]', text)

    def test_checked_example_moves_keep_its_id_and_detached_examples_do_not_run(self):
        block = (
            '/// café [marker]\r\n'
            '///   ```crk test no-run\r\n'
            '///   fn zero() -> i32 { return 0 } // café\r\n'
            '///   fn main() { print(1 / zero()) }\r\n'
            '///   ```\r\n'
        )
        path = self.folder / "moving.crk"
        before = 'fn marker() {}\r\n' + block + 'fn owner() {}\r\n'
        after = block + 'fn owner() {}\r\nfn marker() {}\r\n'
        identities = []
        for source, first_line in ((before, 3), (after, 2)):
            with self.subTest(first_line=first_line):
                raw = source.encode("utf-8")
                path.write_bytes(raw)
                status, text = crank_docs(path, '--check-items', '--json')
                self.assertEqual(status, 0, text)
                result = json.loads(text)
                item, = result["items"]
                example, = result["examples"]
                self.assertEqual(item["example_ids"], [example["id"]])
                self.assertEqual(example["actions"], ["check"])
                identities.append(example["id"])
                start = raw.index(b'```crk')
                stop = raw.index(b'```', start + 3) + 3
                span = example["span"]
                self.assertEqual(span, {
                    "file": str(path.resolve()), "line": first_line, "column": 7,
                    "byte_offset": start, "length": len(raw[start:stop].decode("utf-8")),
                    "byte_length": stop - start,
                })
                doc_span = item["documentation_span"]
                doc_start = raw.index(b'///')
                self.assertEqual(doc_span, {
                    "file": str(path.resolve()), "line": first_line - 1, "column": 1,
                    "byte_offset": doc_start, "length": len(raw[doc_start:stop].decode("utf-8")),
                    "byte_length": stop - doc_start,
                })
                self.assertEqual((item["byte_offset"], item["byte_length"]), (raw.index(b'fn owner'), 2))
                mention, = item["mentions"]
                self.assertEqual(mention, {
                    "file": str(path.resolve()), "line": first_line - 1, "column": 10,
                    "byte_offset": raw.index(b'[marker]'), "length": 8, "byte_length": 8,
                    "symbol": "marker",
                })
        identity = {"file": str(path.resolve()), "kind": "fn", "name": "owner",
                    "occurrence": 1, "ordinal": 1}
        self.assertEqual(identities, [identity, identity])

        # Legacy example discovery still runs this fence. The strict report
        # diagnoses the attachment and never executes its failing body.
        detached = (after.replace('test no-run', 'test').replace('fn owner()', '\r\nfn owner()'))
        path.write_bytes(detached.encode("utf-8"))
        status, text = crank_docs(path, '--check-items', '--json')
        self.assertEqual(status, 1, text)
        result = json.loads(text)
        self.assertEqual((result["items"], result["examples"]), ([], []))
        fault, = result["diagnostics"]
        self.assertEqual((fault["code"], fault["byte_offset"], fault["byte_length"]), ("E820", 0, 3))
        status, text = crank_docs(path, '--json')
        self.assertEqual(status, 1, text)
        self.assertEqual(json.loads(text)["total"], 1)
        path.write_bytes(detached.replace("crk test", "crk test unknown-option").encode("utf-8"))
        status, text = crank_docs(path, '--check-items', '--json')
        self.assertEqual(status, 1, text)
        self.assertEqual([fault["code"] for fault in json.loads(text)["diagnostics"]], ["E820"])

    def test_formatter_round_trip_keeps_checked_comments_and_examples(self):
        path = self.folder / "format.crk"
        path.write_bytes(
            'const LIMIT:i32= 7\r\n'
            '// [ignored] {ignored}\r\n'
            '  /// café [LIMIT] {LIMIT}\r\n'
            '  /// ```crk test\r\n'
            '  /// fn main() { print(7) } // output: 7\r\n'
            '  /// ```\r\n'
            'fn item( x:i32 )->i32 {\r\n'
            'return x+LIMIT\r\n'
            '}\r\n'.encode("utf-8")
        )

        def report():
            status, text = crank_docs(path, '--check-items', '--json')
            self.assertEqual(status, 0, text)
            return json.loads(text)

        before = report()
        command = [sys.executable, ROOT / "crank", "fmt", path]
        formatted = subprocess.run(command, capture_output=True, timeout=30)
        self.assertEqual(formatted.returncode, 0, formatted.stderr)
        checked = subprocess.run([*command, "--check"], capture_output=True, timeout=30)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        raw = path.read_bytes()
        self.assertIn('// [ignored] {ignored}'.encode(), raw)
        self.assertIn('/// café [LIMIT] {LIMIT}'.encode("utf-8"), raw)
        after = report()
        self.assertEqual(after["examples"][0]["id"], before["examples"][0]["id"])
        self.assertEqual(after["passed"], 1)
        link, constant = after["items"][0]["mentions"]
        self.assertEqual((link["symbol"], constant["rendered"]), ("LIMIT", "7"))
        self.assertEqual((link["column"], link["byte_offset"]), (10, raw.index(b'[LIMIT]')))

    def test_editor_and_file_formatter_preserve_checked_spans_and_line_endings(self):
        from crank_lang.tooling import item_docs
        from crank_lang.tooling.source_formatter import format_file, format_source

        path = self.folder / "endings.crk"
        for eol in ("\n", "\r\n"):
            with self.subTest(eol=eol):
                source = eol.join([
                    "const LIMIT:i32=7 // [ignored]",
                    "// ordinary {ignored}",
                    "  /// 🐝 [LIMIT] {LIMIT}",
                    "  /// stale [Missing]",
                    "fn item()->i32{return LIMIT}",
                    "",
                ])
                path.write_bytes(source.encode())
                edited = format_source(source)
                self.assertEqual(edited.count(eol), 5)
                self.assertNotIn("\r", edited.replace(eol, ""))
                self.assertEqual(format_source(edited), edited)
                for formatted in (False, True):
                    if formatted:
                        self.assertEqual(format_file(path), 0)
                        self.assertEqual(format_file(path, check=True), 0)
                        self.assertEqual(path.read_bytes(), edited.encode())
                    raw = path.read_bytes()
                    items, faults, _ = item_docs.check(path)
                    link, constant = items[0]["mentions"]
                    fault, = faults
                    self.assertEqual(fault["code"], "E821")
                    indent = 0 if formatted else 2
                    for site, token, line, column in (
                        (link, b"[LIMIT]", 3, 7),
                        (constant, b"{LIMIT}", 3, 15),
                        (fault, b"[Missing]", 4, 11),
                    ):
                        self.assertEqual((site["line"], site["column"]), (line, column + indent))
                        self.assertEqual((site["byte_offset"], site["byte_length"]), (raw.index(token), len(token)))

    def test_lsp_symbol_rename_invalidates_a_checked_link(self):
        from io import BytesIO

        from crank_lang.tooling.lsp_server import LineIndex, Server, uri_from_path

        path = self.document('fn amount() -> i32 { return 7 }\n'
                             '/// The [amount] is shown.\n'
                             'fn show() { print(amount()) }\n', 'rename.crk')
        status, text = crank_docs(path, '--check-items')
        self.assertEqual(status, 0, text)
        original = path.read_text(encoding="utf-8")
        lines = LineIndex(original)
        server = Server(BytesIO())
        uri = uri_from_path(path.resolve())
        edit = server.rename({"textDocument": {"uri": uri}, "newName": "total",
                              "position": {"line": 0, "character": 4}})
        changes = edit["changes"][uri]
        self.assertEqual(len(changes), 2)
        replacements = [(lines.offset(change["range"]["start"], server.encoding),
                         lines.offset(change["range"]["end"], server.encoding), change["newText"])
                        for change in changes]
        for start, end, value in sorted(replacements, reverse=True):
            original = original[:start] + value + original[end:]
        path.write_text(original, encoding="utf-8")
        status, text = crank_docs(path, '--check-items', '--json')
        self.assertEqual(status, 1, text)
        fault, = json.loads(text)["diagnostics"]
        self.assertEqual((fault["code"], fault["line"], fault["column"]), ("E821", 2, 9))
        path.write_text(original.replace("[amount]", "[total]"), encoding="utf-8")
        status, text = crank_docs(path, '--check-items')
        self.assertEqual(status, 0, text)

    def test_editing_a_constant_invalidates_the_previous_rendering(self):
        path = self.folder / "constant.crk"
        for declaration, code, rendering in (('const LABEL: str = "café"', None, '"café"'),
                                             ('const LABEL: [1]i32 = [1]i32 { 4 }', "E822", None),
                                             ('const LABEL: i32 = 9', None, '9')):
            with self.subTest(declaration=declaration):
                raw = f"{declaration}\r\n/// étiquetter {{LABEL}}\r\nfn item() {{}}\r\n".encode("utf-8")
                path.write_bytes(raw)
                status, text = crank_docs(path, '--check-items', '--json')
                self.assertEqual(status, int(code is not None), text)
                result = json.loads(text)
                if code is None:
                    mention, = result["items"][0]["mentions"]
                    self.assertEqual(mention["rendered"], rendering)
                else:
                    mention, = result["diagnostics"]
                    self.assertEqual(mention["code"], code)
                self.assertEqual((mention["line"], mention["column"], mention["byte_offset"], mention["byte_length"]),
                                 (2, 16, raw.index(b'{LABEL}'), 7))

    def test_checked_item_prose_can_be_checked_without_extracting_examples(self):
        from crank_lang.tooling.item_docs import check

        path = self.document('const AMOUNT: i32 = 8\n'
                             '/// [AMOUNT] {AMOUNT}\n'
                             '/// ```crk test unknown-option\n'
                             '/// invalid example code\n'
                             '/// ```\n'
                             'fn item() {}\n', 'api.crk')
        items, issues, examples = check(path, collect_examples=False)
        self.assertEqual((issues, examples), ([], []))
        link, constant = items[0]["mentions"]
        self.assertEqual((link["symbol"], constant["rendered"]), ("AMOUNT", "8"))
        self.assertEqual(items[0]["example_ids"], [])

    def test_checked_items_reject_ambiguous_constant_names(self):
        path = self.document('const AMOUNT: i32 = 1\n'
                             'const AMOUNT: i32 = 2\n'
                             '/// [AMOUNT] {AMOUNT}\n'
                             'fn item() {}\n', 'api.crk')
        status, text = crank_docs(path, '--check-items', '--json')
        self.assertEqual(status, 1, text)
        self.assertEqual([fault['code'] for fault in json.loads(text)['diagnostics']], ['E821', 'E822'])

    def test_unknown_option_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "doc.md:1: unknown example option 'norun'"):
            doc_tests.examples(self.document(f"{FENCE}crk test norun\nfn main() {{}}\n{FENCE}\n"))

    def test_folder_passes(self):
        self.document(PASSING)
        self.document(MODULE, "module.crk")
        self.assertEqual(crank_docs(self.folder), (0, "5/5 doc examples passed\n"))

    def test_failures_name_the_line_of_the_document(self):
        path = self.document(f"""intro

{FENCE}crk test
fn main() {{ print("one") }}
{FENCE}
{FENCE}text
two
{FENCE}

{FENCE}crk test no-run
fn main() {{ let x: i32 = "no" }}
{FENCE}

{FENCE}crk test
test "wrong" {{ assert(1 == 2) }}
{FENCE}
""")
        status, output = crank_docs(path)
        self.assertEqual(status, 1)
        self.assertIn(f"FAIL {path}:4: output differs\n  --- expected\n  two\n  --- printed\n  one\n", output)
        self.assertIn(f"FAIL {path}:11: check failed\n  {path}:11:26: error[E103]", output)
        self.assertIn(f"FAIL {path}:15: test failed\n  {path}:15:1: wrong [interpreter]: {path}:15:22: error[R010]: Assertion failed\n", output)
        self.assertEqual(output.count("error[R010]"), 1, output)
        self.assertTrue(output.endswith("0/3 doc examples passed\n"), output)

    def test_diagnostics_name_the_document_with_a_noncanonical_temp_path(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from crank import compile_path, evaluate
        path = self.document(f"{FENCE}crk test no-run\nfn main() {{ let x: i32 = \"no\" }}\n{FENCE}\n")
        (example,) = doc_tests.examples(path)
        scratch = self.folder / "scratch"
        (scratch / "child").mkdir(parents=True)
        alias = scratch / "child" / ".."
        with patch.object(doc_tests.tempfile, "TemporaryDirectory", return_value=nullcontext(str(alias))):
            reason = doc_tests.failure(example, evaluate, compile_path)
        self.assertIn(f"{path}:2:26: error[E103]", reason)
        self.assertNotIn(str(scratch.resolve()), reason)

    def test_missing_module_fails_the_example(self):
        path = self.document(f"{FENCE}crk test\nimport absent.{{twice}}\nfn main() {{}}\n{FENCE}\n")
        status, output = crank_docs(path)
        self.assertEqual(status, 1)
        self.assertIn(f"FAIL {path}:2: run failed\n", output)
        self.assertIn("Module file not found", output)

    def test_json_report(self):
        import json
        path = self.document(f"{FENCE}crk test\nfn main() {{ print(1) }}\n{FENCE}\n{FENCE}text\n2\n{FENCE}\n\n{FENCE}crk test\nfn one() -> i32 {{ return 1 }}\n{FENCE}\n")
        run = subprocess.run([sys.executable, ROOT / "crank", "test", path, "--docs", "--json"], capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1)
        report = json.loads(run.stdout)
        self.assertEqual((report["ok"], report["passed"], report["total"]), (False, 1, 2))
        self.assertEqual([(e["line"], e["actions"], e["ok"]) for e in report["examples"]], [(2, ["run"], False), (9, ["check"], True)])
        self.assertIn("output differs", report["examples"][0]["reason"])
        self.assertIsNone(report["examples"][1]["reason"])

    def test_input_block_feeds_the_program(self):
        program = ('import "core:host"\nimport "core:io"\n\nfn main(system: host.Host) -> io.Error!void {\n'
                   '    with IO = host.stdio(system) {\n        mut heap = system_allocator()\n'
                   '        let bytes = try io.read_all(mut heap)\n        try io.write_all(bytes)\n    }\n}\n')
        path = self.document(f"{FENCE}crk test\n{program}{FENCE}\n\n{FENCE}input\nhello\n{FENCE}\n\n{FENCE}text\nhello\n{FENCE}\n")
        (example,) = doc_tests.examples(path)
        self.assertEqual((example.stdin, example.expected), (b"hello\n", "hello"))
        self.assertEqual(crank_docs(path), (0, "1/1 doc examples passed\n"))
        path.write_text(path.read_text().replace("input\nhello", "input\nother"))
        status, output = crank_docs(path)
        self.assertEqual(status, 1)
        self.assertIn("--- printed\n  other\n", output)

    @unittest.skipUnless(shutil.which("clang"), "Clang required")
    def test_backend_runs_the_compiled_program(self):
        path = self.document(f"{FENCE}crk test\nfn main() {{ print(6 * 7) }}\n{FENCE}\n{FENCE}text\n42\n{FENCE}\n")
        self.assertEqual(crank_docs(path, "--backend", "native"), (0, "1/1 doc examples passed\n"))

    def test_doc_test_children_receive_both_budgets_only_for_test_blocks(self):
        from unittest.mock import patch
        from crank import compile_path, evaluate
        path = self.document(f'{FENCE}crk test\nfn main() {{}}\ntest "ok" {{ assert(true) }}\n{FENCE}\n')
        with patch.object(doc_tests.subprocess, "run") as child:
            child.return_value.returncode = 0
            child.return_value.stdout = child.return_value.stderr = b""
            status = doc_tests.run([path], evaluate, compile_path, lambda _: None, steps=500,
                                   backend="all", timeout_ms=1234, as_json=True)
        self.assertEqual(status, 0)
        commands = [call.args[0] for call in child.call_args_list]
        self.assertEqual([cmd[2] for cmd in commands], ["run", "run", "run", "test"])
        for cmd in commands[:-1]:
            self.assertNotIn("--compiled-timeout-ms", cmd)
        self.assertEqual(commands[-1][-4:], ["--steps", "500", "--compiled-timeout-ms", "1234"])

    def test_backend_output_is_compared(self):
        from unittest.mock import patch
        from crank import compile_path, evaluate
        (example,) = doc_tests.examples(self.document(f"{FENCE}crk test\nfn main() {{ print(6 * 7) }}\n{FENCE}\n{FENCE}text\n42\n{FENCE}\n"))
        with patch.object(doc_tests, "_compiled", return_value=(True, "41\n")) as compiled:
            reason = doc_tests.failure(example, evaluate, compile_path, backend="all")
        self.assertEqual(reason, "output differs [native]\n--- expected\n42\n--- printed\n41")
        self.assertEqual(compiled.call_args.args[1:], ("run", compiled.call_args.args[2], "native"))
        with patch.object(doc_tests, "_compiled", return_value=(False, "boom")):
            self.assertEqual(doc_tests.failure(example, evaluate, compile_path, backend="wasm"), "run failed [wasm]\nboom")

    def test_filter_selects_by_file_and_line(self):
        path = self.document(f"{FENCE}crk test\nfn main() {{ print(1) }}\n{FENCE}\n\n{FENCE}crk test\nfn main() {{ print(2) }}\n{FENCE}\n{FENCE}text\n3\n{FENCE}\n")
        self.assertEqual(crank_docs(path, "--filter", "doc.md:2"), (0, "1/1 doc examples passed\n"))
        self.assertEqual(crank_docs(path, "--filter", "doc.md:6")[0], 1)
        status, output = crank_docs(path, "--filter", "nowhere")
        self.assertEqual(status, 1)
        self.assertIn("--filter 'nowhere' matches none of the 2 doc examples", output)

    def test_files_of_one_block_and_modules_beside_the_document(self):
        (self.folder / "beside.crk").write_text("export fn three(x: i32) -> i32 { return x * 3 }\n")
        path = self.document(f"intro\n\n{FENCE}crk test\n// file: math.crk\nexport fn twice(x: i32) -> i32 {{ return x * 2 }}\n\n"
                             f"// file: main.crk\nimport math.{{twice}}\nimport beside.{{three}}\nfn main() {{ print(twice(21), three(2)) }}\n{FENCE}\n{FENCE}text\n42 6\n{FENCE}\n")
        (example,) = doc_tests.examples(path)
        self.assertEqual((example.line, example.name, [name for name, _ in example.others]), (8, "main.crk", ["math.crk"]))
        self.assertEqual(crank_docs(path), (0, "1/1 doc examples passed\n"))
        path.write_text(path.read_text().replace("twice(21)", "twice(true)"))
        status, output = crank_docs(path)
        self.assertEqual(status, 1)
        self.assertIn(f"{path}:10:", output)
        path.write_text(path.read_text().replace("twice(true)", "twice(21)").replace("return x * 2", "return x * true"))
        status, output = crank_docs(path)
        self.assertEqual(status, 1)
        self.assertIn(f"{path}:5:", output)
        self.assertNotIn("math.crk:", output)

    def test_crank_test_of_a_module_runs_its_doc_examples(self):
        path = self.document(f"/// {FENCE}crk test\n/// fn main() {{ print(1) }} // output: 1\n/// {FENCE}\nfn one() -> i32 {{ return 1 }}\n\n"
                             'test "one" { assert(one() == 1) }\n', "module.crk")
        run = subprocess.run([sys.executable, ROOT / "crank", "test", path], capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("1/1 tests passed", run.stdout)
        self.assertTrue(run.stdout.endswith("1/1 doc examples passed\n"), run.stdout)
        path.write_text(path.read_text().replace("output: 1", "output: 2"))
        run = subprocess.run([sys.executable, ROOT / "crank", "test", path], capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 1)
        self.assertIn("1/1 tests passed", run.stdout)
        self.assertIn(f"FAIL {path}:2: output differs", run.stdout)

    def test_examples_of_the_repository(self):
        from crank import compile_path, evaluate
        lines = []
        status = doc_tests.run([ROOT / "SPEC.md", ROOT / "docs", ROOT / "core"], evaluate, compile_path, lines.append)
        self.assertEqual(status, 0, "\n".join(lines))
        self.assertNotEqual(lines[-1], "0/0 doc examples passed")

    def test_core_modules_have_examples(self):
        documented = {path.stem for path in sorted((ROOT / "core").glob("*.crk")) if doc_tests.examples(path)}
        self.assertLessEqual({"map", "bytes", "text", "sort", "option", "pool", "parse", "set", "key_map", "key_set",
                              "owned_list", "utf8", "format", "path", "io", "fs"}, documented)


if __name__ == "__main__":
    unittest.main()

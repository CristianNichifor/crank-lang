"""Run the pinned malformed inputs through both Crank drivers and Python."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Parser
from crank_lang.interpreter.runtime import Interpreter
from tools.checks import selfhost_diagnostics as diagnostics, selfhost_inventory as scan
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]


class DiagnosticTests(unittest.TestCase):
    def test_every_pin_is_a_python_parser_rejection_with_the_declared_code(self):
        for name, code in diagnostics.CASES.items():
            with self.subTest(name=name):
                data = (ROOT / diagnostics.REJECT / f"{name}.crk").read_bytes()
                source = data.decode("utf-8")
                self.assertEqual(source.splitlines()[0], f"// expect: {code}")
                parser = Parser(source)
                parser.program()
                self.assertTrue(parser.diagnostics)
                self.assertEqual(parser.diagnostics[0].code, code)

    def test_driver_tokens_and_first_errors_for_each_code(self):
        lexer = ROOT / "selfhost/driver.crk"
        parser = ROOT / "selfhost/parser-driver.crk"
        programs = {path: checked(path) for path in (lexer, parser)}

        def interpreted(path, data, check):
            lines = []
            result = Interpreter(programs[path], lines.append, input_reader=BytesIO(data).read, limit=500_000).run()
            self.assertIsNone(result.error)
            self.assertEqual(result.value, 0)
            return check(("\n".join(lines) + "\n").encode("ascii"))

        # Parse each driver once. The native workflow covers the complete corpus.
        first = {}
        for name, code in diagnostics.CASES.items():
            first.setdefault(code, name)
        selected = {name: code for code, name in first.items()}
        output = StringIO()
        with (patch.object(scan, "compare", interpreted), patch.object(diagnostics, "REJECT", ROOT / "tests/reject"),
              patch.object(diagnostics, "CASES", selected)):
            with redirect_stdout(output):
                status = diagnostics.main(["--lexer", str(lexer), "--parser", str(parser)])
        report = json.loads(output.getvalue())
        self.assertEqual(status, 0, report["diagnostic_errors"])
        count = len(selected)
        self.assertEqual(report["counts"], {"lexer": {"match": count}, "parser": {"diagnostic_match": count}})
        self.assertEqual({Path(row["path"]).stem: row["parser"]["worker"]["code"] for row in report["files"]},
                         selected)

    def test_wrong_code_location_and_limits_are_not_rejections(self):
        source = "//é🙂\nfn broken(x:i32 -> i32 { return x }"
        row = dict(path="tests/reject/array-repeat-two-values.crk", lexer=dict(status="match"))
        report = dict(files=[row])
        valid = b"ERR E002 10 25 27 2 17"
        row["parser"] = scan.parser_result(scan.SourceParser(source), valid)
        self.assertEqual(list(diagnostics.errors(report)), [])
        for bad in (b"ERR E002 9 25 27 2 17", b"ERR E002 10 21 23 2 17", b"ERR E002 10 25 27 2 16",
                    *(valid.replace(b"E002", code) for code in (b"E001", b"E900", b"E003", b"E004"))):
            with self.subTest(bad=bad):
                row["parser"] = scan.parser_result(scan.SourceParser(source), bad)
                self.assertTrue(list(diagnostics.errors(report)))
        row["parser"] = dict(status="match")
        self.assertTrue(list(diagnostics.errors(report)))
        row["parser"] = scan.parser_result(scan.SourceParser(source), valid)
        row["path"] = "tests/reject/typed-error-no-variants.crk"
        self.assertTrue(list(diagnostics.errors(report)))

    def test_survey_ignores_semantic_only_errors(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / "type.crk").write_text("fn bad() -> i32 { return true }")
            broken = folder / "syntax.crk"
            broken.write_text("fn bad() -> i32 {")
            with patch.object(diagnostics, "REJECT", folder):
                self.assertEqual(set(diagnostics.paths(True)) - set(diagnostics.paths(False)), {broken})

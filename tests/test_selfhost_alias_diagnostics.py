"""Alias and constant type diagnostics before module resolution, against Python."""
from io import BytesIO
from pathlib import Path
import unittest

from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked
from tools.checks.selfhost_inventory import parser_result
from tools.checks.selfhost_trees import SourceParser


ROOT = Path(__file__).resolve().parents[1]


class AliasDiagnostics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.driver = checked(ROOT / "selfhost/parser-driver.crk")

    def compare(self, text, code=None):
        output = []
        result = Interpreter(self.driver, output.append, input_reader=BytesIO(text.encode()).read, limit=500_000).run()
        self.assertIsNone(result.error)
        self.assertEqual(result.value, 0)
        row = parser_result(SourceParser(text), ("\n".join(output) + "\n").encode())
        self.assertEqual(row["status"], "diagnostic_match" if code else "match", row)
        if code:
            self.assertEqual(row["python"]["code"], code)

    def test_cycles_and_first_error_order(self):
        for text, code in (
            ("type A = A", "E709"),
            ("// α\r\ntype A = B type B = C type C = [2]A", "E709"),
            ("type Alias = Box(Result) type Result = Alias", "E709"),
            ("type Loop = Loop fn missing( {}", "E002"),
            ("const C: Arena = 0 type Loop = Loop", "E709"),
        ):
            with self.subTest(text=text):
                self.compare(text, code)

    def test_constant_types_and_aggregate_reads(self):
        for annotation in ("[2][3]time.Instant", "[2]task.Executor", "[]i64", "Id(u32)", "Slab(u8)",
                           "Buffer(u8)", "ByteBuilder"):
            with self.subTest(annotation=annotation):
                self.compare(f"const K: {annotation} = 0", "E708")
        self.compare("type Borrowed = ref u32 const C: Borrowed = 0", "E708")
        self.compare("const K: slice = 0", "E102")
        self.compare("const NUM: i32 = VALUE type Item { n: i32 } const VALUE: Item = Item { n: 1 }", "E705")

    def test_type_names_in_other_namespaces_are_not_alias_references(self):
        for text in (
            "type A = lib.A type B = Box(A) type C = Box(A, B)",
            'type Byte = u8 type Bytes = []Byte const MESSAGE: Bytes = "abc"',
            "type Clock { v: i32 } const C: Clock = Clock { v: 1 }",
            'import "kit:timepiece"\nconst C: timepiece.Clock = timepiece.START',
            "type Own = Buffer(u8) type Wrap = []Own",
            "type Unknown = External const X: Unknown = External { x: 1 }",
        ):
            with self.subTest(text=text):
                self.compare(text)

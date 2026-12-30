"""Constant tables are compared by content. Every test still runs."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import crank
from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
from crank_lang.ir.ir import ProgramIR
from crank_lang.tooling import selection_shadow as shadow
from crank_lang.tooling.run_tests import cases


TOKEN = Token("name", "f", 0, 1, 1, 1, "main.crk")


def read(table):
    return Node("static_table", TOKEN, table.name, attrs={"static_table": table})


class StaticTableSnapshots(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.entry = Path(folder.name) / "main.crk"
        self.report = Path(folder.name) / "shadow.json"
        compiler = patch.object(shadow, "compiler_digest", return_value="compiler")
        compiler.start()
        self.addCleanup(compiler.stop)
        self.table = StaticTable("LIMITS", Ty("array", Ty("i32"), 2), (1, 2))
        call = Node("call", TOKEN, children=[Node("name", TOKEN, "lookup")])
        self.lookup = Node("fn", TOKEN, "lookup", [read(self.table)])
        tests = [Node("fn", TOKEN, "reader", [call]), Node("fn", TOKEN, "independent")]
        self.ir = ProgramIR(functions={f.value: f for f in (*tests, self.lookup)}, tests=tests)
        self.cases = cases(tests, str(self.entry))

    def measure(self):
        result = shadow.record(self.report, self.ir, self.entry, self.cases, [])
        self.assertEqual(result["executed"], [case.name for case in self.cases])
        return result

    def test_values_are_compared_even_when_the_symbol_is_unchanged(self):
        self.measure()
        warm = self.measure()
        self.assertEqual((warm["selected"], warm["tests"][0]["always"]), ([], []))
        symbol = self.table.symbol
        # Direct assignments model a collision of the short symbol checksum.
        for values in ((1, 3), (True, 3), (None, 3), ("1", 3), ((1, 3),), ((1,), 3), (1, 2)):
            with self.subTest(values=values):
                self.table.values = values
                self.assertEqual(self.table.symbol, symbol)
                changed = self.measure()
                self.assertEqual(changed["selected"], ["reader"])
                self.assertEqual(changed["tests"][0]["reason"], "changed")
                self.assertEqual(self.measure()["selected"], [])
        self.table.ty = Ty("array", Ty("u32"), 2)
        self.assertEqual(self.measure()["selected"], ["reader"])

    def test_tables_with_one_symbol_keep_their_places(self):
        other = StaticTable("LIMITS", self.table.ty, (3, 4))
        other.symbol = self.table.symbol
        self.lookup.children.append(read(other))
        self.measure()
        self.assertEqual(self.measure()["selected"], [])
        self.table.values, other.values = other.values, self.table.values
        self.assertEqual(self.measure()["selected"], ["reader"])

    def test_unknown_contents_keep_only_their_caller(self):
        for field, value in (("values", (1.5, 2)), ("values", ((1, b"2"),)), ("values", [1, 2]), ("ty", None), ("key", 7)):
            with self.subTest(field=field, value=value):
                original = getattr(self.table, field)
                setattr(self.table, field, value)
                self.measure()
                warm = self.measure()
                self.assertEqual(warm["selected"], ["reader"])
                self.assertEqual(warm["tests"][0]["always"], ["static-table"])
                self.assertEqual(warm["tests"][1]["reason"], "unchanged")
                setattr(self.table, field, original)
                # The preceding snapshot still counts for one comparison.
                self.assertEqual(self.measure()["selected"], ["reader"])
                self.assertEqual(self.measure()["selected"], [])

    def test_unmatched_table_reads_stay_selected(self):
        missing = Node("static_table", TOKEN, "missing")
        extra = Node("literal", TOKEN, 1, attrs={"elsewhere": self.table})
        for node in (missing, extra):
            with self.subTest(kind=node.kind):
                self.lookup.children = [read(self.table), node]
                self.measure()
                warm = self.measure()
                self.assertEqual(warm["selected"], ["reader"])
                self.assertIn("static-table", warm["tests"][0]["always"])


class StaticTableCLI(unittest.TestCase):
    def test_table_edits_select_their_readers_and_run_everything(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "main.crk"
        report = source.with_suffix(".json")
        names = ["scalars", "records", "independent"]

        def check(scalar, record, selected, reason, failed=()):
            source.write_text(f'''type Rule {{ name: str, high: i32 }}
const LIMITS: [2]i32 = [2]i32 {{ 3, {scalar} }}
const RULES: [2]Rule = [2]Rule {{ Rule {{ name: "a", high: 3 }}, Rule {{ name: "b", high: {record} }} }}
fn limit(i: usize) -> i32 {{ return LIMITS[i] }}
fn high(i: usize) -> i32 {{ return RULES[i].high }}
fn main() {{}}
test "scalars" {{ assert(limit(1) <= 6) }}
test "records" {{ assert(high(1) <= 6) }}
test "independent" {{ assert(3 == 3) }}
''')
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                status = crank.main(["test", str(source), "--json", "--selection-shadow", str(report)])
            result = json.loads(out.getvalue())
            self.assertEqual(status, 1 if failed else 0, result)
            for name in names:
                self.assertIn(f"{'FAIL' if name in failed else 'PASS'} {name}", result["output"])
            data = json.loads(report.read_text())
            self.assertEqual((data["executed"], data["selected"], data["reason"]), (names, selected, reason))
            self.assertEqual(data["missed_failures"], [])
            for row in data["tests"]: self.assertEqual(row["always"], [])

        check(5, 5, names, "cold")
        check(5, 5, [], "compare")
        check(6, 5, ["scalars"], "compare")
        check(6, 6, ["records"], "compare")
        check(9, 6, ["scalars"], "compare", failed=("scalars",))
        check(5, 6, names, "previous-failure")
        check(5, 6, [], "compare")


if __name__ == "__main__":
    unittest.main()

"""Any number of copies of generic functions, data and closure templates; no chain of copies without end."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
REJECT = ROOT / "tests" / "reject"
COUNT = 600


def diagnostic(path):
    _, checker, found, _ = compile_path(path)
    if found: return found[0], len(found)
    try: lower(checker)
    except Fault as fault: return fault.diagnostic, 1
    return None, 0


def compiled(source):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "main.crk"
        path.write_text(source)
        _, checker, found, _ = compile_path(path)
        assert not found, [d.message for d in found]
        return lower(checker)


class ChainTests(unittest.TestCase):
    def chain(self, name, start, copies, limit):
        found, errors = diagnostic(REJECT / f"endless-copies-{name}.crk")
        self.assertEqual((found.code, errors), ("E183", 1), found.message)
        self.assertEqual(found.message, f"{start} starts a chain of copies of {copies[0].split('(')[0]} {limit}: "
                                        + " -> ".join([start, *copies]) + " -> ...")
        self.assertIn("Each copy ", found.hint)

    def test_the_error_names_the_start_and_the_first_copies(self):
        deep = "whose types nest more than 64 levels"
        for name, start, copies in [
                ("buffer", "main", ["f(i32)", "f(Buffer(i32))", "f(Buffer(Buffer(i32)))", "f(Buffer(Buffer(Buffer(i32))))"]),
                ("slice", "main", ["f(i32)", "f([]i32)", "f([][]i32)", "f([][][]i32)"]),
                ("data", "main", ["f(i32)", "f(Box(i32))", "f(Box(Box(i32)))", "f(Box(Box(Box(i32))))"]),
                ("mutual", "main", ["f(i32)", "g(Buffer(i32))", "f([]Buffer(i32))", "g([][]Buffer(i32))"]),
                ("two-calls", "main", ["f(i32)", "f([]i32)", "f([][]i32)", "f([][][]i32)"]),
                ("associated-type", "main", ["g(i32)", "g(Box(i32))", "g(Box(Box(i32)))", "g(Box(Box(Box(i32))))"]),
                ("trait", "main", ["Deep.deep(i32)", "Deep.deep(Box(i32))", "Deep.deep(Box(Box(i32)))", "Deep.deep(Box(Box(Box(i32))))"]),
                ("trait-default", "Deep.deep", ["again(i32)", "again(Box(i32))", "again(Box(Box(i32)))", "again(Box(Box(Box(i32))))"]),
                ("for-mut", "main", ["f(Map(i32))", "f(Map(Map(i32)))", "f(Map(Map(Map(i32))))", "f(Map(Map(Map(Map(i32)))))"]),
                ("ref-fn-type", "main", ["walk(u8)", "walk(Buffer(u8))", "walk(Buffer(Buffer(u8)))", "walk(Buffer(Buffer(Buffer(u8))))"])]:
            with self.subTest(name=name): self.chain(name, start, copies, deep)

    def test_closures_passed_to_the_next_copy(self):
        for name in ("closure", "closure-two-calls"):
            with self.subTest(name=name): self.chain(name, "main", ["walk"] * 4, "that is longer than 64")
        self.chain("closure-in-closure", "main", ["outer", "closure in outer"] * 2, "that is longer than 64")

    def test_a_type_whose_name_doubles(self):
        found, _ = diagnostic(REJECT / "endless-copies-pair.crk")
        self.assertIn("main starts a chain of copies of f whose type names exceed 4096 characters: "
                      "main -> f(i32) -> f(Pair(i32, i32)) -> ", found.message)

    def test_the_command_prints_one_error_and_ends(self):
        for path in sorted(REJECT.glob("endless-copies-*.crk")):
            with self.subTest(path=path.name):
                began = time.monotonic()
                run = subprocess.run([sys.executable, ROOT / "crank.py", "check", path], capture_output=True, text=True, timeout=60,
                                     env={**os.environ, "NO_COLOR": "1"})
                output = run.stdout + run.stderr
                self.assertNotEqual(run.returncode, 0)
                self.assertNotIn("Traceback", output)
                self.assertEqual(output.count("error["), 1, output)
                self.assertIn(path.read_text().splitlines()[0].removeprefix("// expect: "), output)
                self.assertLess(time.monotonic() - began, 30)

    def test_a_type_that_the_source_nests(self):
        def nested(levels):
            return f"fn f(comptime T: Type) -> i32 {{ return 1 }}\nfn main() {{ print(f({'Buffer(' * levels}i32{')' * levels})) }}\n"
        compiled(nested(64))
        with self.assertRaises(Fault) as caught: compiled(nested(65))
        self.assertEqual(caught.exception.diagnostic.message, "A type argument of f nests 65 levels; the limit is 64")

    def test_chains_that_end(self):
        # The types change and come back, so the copies are finitely many.
        ir = compiled("fn f(comptime A: Type, comptime B: Type, n: i32) -> i32 {\n    if n == 0 { return 0 }\n"
                      "    return f(B, A, n - 1) + f(Buffer(i32), B, n - 1)\n}\nfn main() { print(f(i32, u8, 3)) }\n")
        self.assertEqual(sum(name.startswith("f__ct_") for name in ir.functions), 7)
        ir = compiled("fn f(comptime N: usize, n: i32) -> usize where N <= 100 {\n    if n == 0 { return N }\n"
                      "    return f(100 - N, n - 1)\n}\nfn main() { print(f(1, 3)) }\n")
        self.assertEqual(sum(name.startswith("f__ct_") for name in ir.functions), 2)


class CountTests(unittest.TestCase):
    def output(self, ir):
        machine = Interpreter(ir)
        return machine.invoke(ir.functions["total"])

    def test_functions_and_data(self):
        lines = ["type Box(comptime T: Type) { value: T }", "fn one(comptime T: Type, box: ref Box(T)) -> i32 { return 1 }"]
        lines += [f"type Item{i} {{ value: i32 }}" for i in range(COUNT)]
        lines += ["fn total() -> i32 {", "    mut sum = 0"]
        lines += [f"    sum += one(Box(Item{i}) {{ value: Item{i} {{ value: {i} }} }})" for i in range(COUNT)]
        ir = compiled("\n".join([*lines, "    return sum", "}", ""]))
        self.assertEqual(sum(name.startswith("one__ct_") for name in ir.functions), COUNT)
        self.assertEqual(sum("display_name" in record.attrs for record in ir.records.values()), COUNT)
        self.assertEqual(self.output(ir), COUNT)

    def test_closures_of_one_function(self):
        lines = ["fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 { return f(x) }", "fn total() -> i32 {", "    mut sum = 0"]
        lines += [f"    sum += apply({i}, fn [] (x: i32) -> i32 {{ return x }})" for i in range(COUNT)]
        ir = compiled("\n".join([*lines, "    return sum", "}", ""]))
        self.assertEqual(sum(name.startswith("apply__closure") for name in ir.functions), COUNT)
        self.assertEqual(self.output(ir), COUNT * (COUNT - 1) // 2)


if __name__ == "__main__":
    unittest.main()

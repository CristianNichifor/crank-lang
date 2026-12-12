"""fail X, catch followed by a leaving statement, and range loops lower to forms every backend already had."""
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import CBackend
from direct_wasm import DirectWasmBackend
from ir import lower
from modules import compile_path


def emitted(source):
    """The C source and the Direct Wasm module of a program without trap reports."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        assert not diagnostics, diagnostics
        # Names the compiler makes hold the source offset of their catch.
        c = re.sub(r"(_(?:catch|caught))_\d+", r"\1", CBackend(lower(checker)).generate()[0])
        return c, DirectWasmBackend(checker).generate()[0]


LEAVING = """error Fault { Bad, Worse }
fn read(n: i32) -> Fault!i32 {
    if n < 0 { FAIL_BAD }
    return n * 2
}
fn named(n: i32) -> Fault!i32 {
    let value = read(n) catch |e| FAIL_E
    return value + 1
}
export fn total(n: i32) -> i32 {
    mut sum = 0
    mut i = -3
    rows: while i < n {
        i += 1
        let value = read(i) catch |_e| CONTINUE
        sum += named(i) catch |_e| BREAK
        sum += value + (read(i) catch |_e| RETURN)
    }
    return sum
}
fn main() {}
"""
NEW = {"FAIL_BAD": "fail Fault.Bad()", "FAIL_E": "fail e", "CONTINUE": "continue rows", "BREAK": "break", "RETURN": "return -1"}
OLD = {"FAIL_BAD": "return fail(Fault.Bad())", "FAIL_E": "{ return fail(e) }", "CONTINUE": "{ continue rows }",
       "BREAK": "{ break }", "RETURN": "{ return -1 }"}


def spelled(source, words):
    for word, text in words.items(): source = source.replace(word, text)
    return source


class LeavingTests(unittest.TestCase):
    def test_both_spellings_emit_the_same_code(self):
        source = LEAVING.replace("sum += value + (read(i) catch |_e| RETURN)",
                                 "let again = read(i) catch |_e| RETURN\n        sum += value + again")
        self.assertEqual(emitted(spelled(source, NEW)), emitted(spelled(source, OLD)))

    def test_no_binding_costs_nothing(self):
        # catch fail X reads no error value, so it is never larger than catch |_e| fail X.
        source = LEAVING.replace("sum += value + (read(i) catch |_e| RETURN)", "sum += value")
        bound, unbound = spelled(source, NEW), spelled(source.replace("|_e| ", ""), NEW)
        self.assertLessEqual(len(emitted(unbound)[1]), len(emitted(bound)[1]))


if __name__ == "__main__":
    unittest.main()

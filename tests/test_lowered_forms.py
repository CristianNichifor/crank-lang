"""The check after lowering does not search the lowered program for source forms again."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend import error_handlers, task_forms
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

TASKS = '''import "core:option"
error Error { include task.Error }
fn twice(n: i32) -> i32 { return n * 2 }
fn run() -> Error!i32 {
    mut total = 0
    try task_scope group = task.scope(task.sequential(), task.Policy.fail_fast) {
        let one = try spawn group, twice(4)
        total = try task.join(move one)
    }
    let why = Error.Cancelled
    return total + error_message(why).len as i32
}
fn main() -> i32 { return run() catch 9 }
'''


class LoweredFormsTests(unittest.TestCase):
    def runs(self, path):
        """How often each search ran while path was checked and lowered."""
        rewrites, texts = [], []
        run, add = task_forms._Rewriter.run, error_handlers.add_text_functions
        with mock.patch.object(task_forms._Rewriter, "run", lambda self: (rewrites.append(1), run(self))[1]), \
             mock.patch.object(error_handlers, "add_text_functions", lambda program: (texts.append(1), add(program))[1]):
            _, checker, diagnostics, _ = ModuleLoader().load(path)
            self.assertEqual(diagnostics, [])
            before = len(rewrites), len(texts)
            try: lower(checker)
            finally: self.after = len(rewrites) - before[0], len(texts) - before[1]
        return before

    def test_a_lowered_program_is_not_searched(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_text(TASKS)
            self.assertEqual(self.runs(source), (1, 1))
            self.assertEqual(self.after, (0, 0))

    def test_team_calls_in_a_closure_block_are_still_searched_for(self):
        # The first pass does not read a block inside a closure: the check of the lowered program reports this one.
        with self.assertRaises(Fault) as found:
            self.runs(ROOT / "tests" / "reject" / "work-team-in-closure-block.crk")
        self.assertEqual(found.exception.diagnostic.code, "E303")
        self.assertEqual(self.after[0], 1)


if __name__ == "__main__":
    unittest.main()

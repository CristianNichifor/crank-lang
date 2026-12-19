"""End-to-end tests for the explicit local worker bridge."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent

PROGRAM = """fn tally(limit: i32) -> i32 {
    mut sum: i32 = 0
    for i in 0..limit { sum += i }
    return sum
}

fn compute(executor: task.Executor, n: i32) -> task.Error!i32 {
    mut sum: i32 = 0
    try task_scope group = task.scope(executor, task.Policy.join_all) {
        let first = try spawn group, tally(n)
        let second = try spawn group, tally(n + 1)
        sum = try task.join(move first) + try task.join(move second)
    }
    return sum
}

fn main(host: Host) -> i32 { return compute(task.parallel(host), 17) catch -1 }

test "sum of consecutive ranges" { assert_equal(try compute(task.sequential(), 17), 289) }
"""


class ProgramTests(unittest.TestCase):
    def probe(self, source, error=None, *, run_once=False):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'custom program.crk'
            path.write_text(source)
            run = subprocess.run([sys.executable, HERE / 'program.py', path, *(['--run'] if run_once else [])], cwd=work,
                                 capture_output=True, text=True, timeout=60)
        if error:
            self.assertNotEqual(run.returncode, 0)
            self.assertIn('Wasm task probe refused', run.stderr)
            self.assertIn(error, run.stderr)
            self.assertNotIn('Traceback', run.stderr)
        else:
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)

    def test_two_distinct_entry_programs(self):
        for source, expected, groups in [(PROGRAM, 289, 1), ((HERE / 'spawn_pair.crk').read_text(), 0, 16)]:
            with self.subTest(groups=groups):
                result = self.probe(source)
                self.assertEqual([result[key] for key in ('scalar', 'refused', 'threaded')], [expected] * 3)
                self.assertEqual(result['submissions'], groups)
                self.assertGreater(result['workerThreadId'], 0)

    def test_single_execution(self):
        result = self.probe(PROGRAM, run_once=True)
        self.assertEqual(result['result'], 289)
        self.assertEqual(result['submissions'], 1)
        self.assertGreater(result['threadId'], 0)
        self.assertNotIn('scalar', result)

    def test_unsupported_programs(self):
        for source, reason in [
            ('fn main() -> i32 { return 0 }', 'task.parallel'),
            (PROGRAM.replace('sum = try task.join', 'let third = try spawn group, tally(n)\n        sum = try task.join'), 'exactly two'),
            (PROGRAM.replace('return sum', 'return sum + unknown_name', 1), 'E101'),
            (PROGRAM.replace('return compute', 'print("effect") return compute'), 'host effects'),
            (PROGRAM.replace('return sum', 'if limit > 100 { return tally(limit - 1) } return sum', 1), 'recursive calls'),
            (PROGRAM.replace('return compute', 'if true { return 9 } return compute'), 'no parallel group executed'),
        ]:
            with self.subTest(reason=reason):
                self.probe(source, reason)


if __name__ == '__main__':
    unittest.main()

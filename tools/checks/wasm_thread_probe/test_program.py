"""End-to-end tests for the explicit local worker bridge."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent

PAIR = """fn tally(limit: i32) -> i32 {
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

"""

PROGRAM = PAIR + """fn main(host: Host) -> i32 { return compute(task.parallel(host), 17) catch -1 }

test "sum of consecutive ranges" { assert_equal(try compute(task.sequential(), 17), 289) }
"""


MULTI = PAIR + """fn scaled(limit: i32, factor: i32) -> i32 {
    mut sum: i32 = 0
    for i in 0..limit { sum += i * factor }
    return sum
}

fn weighted(executor: task.Executor, n: i32) -> task.Error!i32 {
    mut total: i32 = 0
    try task_scope group = task.scope(executor, task.Policy.join_all) {
        let left = try spawn group, scaled(n, 2)
        let right = try spawn group, scaled(n, 3)
        let extra = try spawn group, scaled(n, 4)
        total = try task.join(move left) + try task.join(move right) + try task.join(move extra)
    }
    return total
}

fn check(executor: task.Executor) -> task.Error!i32 {
    let a = try compute(executor, 17)
    let b = try weighted(executor, 10)
    let c = try compute(executor, 3)
    return a + b + c
}

fn main(host: Host) -> i32 { return check(task.parallel(host)) catch -1 }

test "reuse worker for different task groups" { assert_equal(try check(task.sequential()), 703) }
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

    def test_distinct_entry_programs(self):
        for source, expected, groups in [(PROGRAM, 289, 1), ((HERE / 'spawn_pair.crk').read_text(), 0, 16),
                                         ((HERE / 'spawn_three.crk').read_text(), 0, 4)]:
            with self.subTest(groups=groups):
                result = self.probe(source)
                self.assertEqual([result[key] for key in ('scalar', 'refused', 'threaded')], [expected] * 3)
                self.assertEqual(result['submissions'], groups)
                self.assertGreater(result['workerThreadId'], 0)

    def test_reuse_across_distinct_group_sites(self):
        result = self.probe(MULTI)
        self.assertEqual([result[key] for key in ('scalar', 'refused', 'threaded')], [703] * 3)
        self.assertEqual(result['submissions'], 3)
        self.assertGreater(result['workerThreadId'], 0)

    def test_single_execution(self):
        result = self.probe(MULTI, run_once=True)
        self.assertEqual(result['result'], 703)
        self.assertEqual(result['submissions'], 3)
        self.assertGreater(result['threadId'], 0)
        self.assertNotIn('scalar', result)

    def test_unsupported_programs(self):
        for source, reason in [
            (MULTI.replace('let extra = try spawn group, scaled(n, 4)', 'let extra = scaled(n, 4)')
             .replace('let right = try spawn group, scaled(n, 3)', 'let right = scaled(n, 3)')
             .replace('try task.join(move right) + try task.join(move extra)', 'right + extra'), 'weighted line'),
            (MULTI.replace('scaled(n, 3)', 'nested(executor, n)') +
             '\nfn nested(executor: task.Executor, n: i32) -> i32 { return compute(executor, n) catch -1 }',
             'nested task groups are unsupported in compute'),
            ('fn main() -> i32 { return 0 }', 'task.parallel'),
            (PROGRAM.replace('let second = try spawn group, tally(n + 1)', 'let second = tally(n + 1)')
             .replace('try task.join(move second)', 'second'), 'at least two'),
            (PROGRAM.replace('return sum', 'return sum + unknown_name', 1), 'E101'),
            (PROGRAM.replace('return compute', 'print("effect") return compute'), 'host effects'),
            (PROGRAM.replace('return sum', 'if limit > 100 { return tally(limit - 1) } return sum', 1), 'recursive calls'),
            (PROGRAM.replace('return compute', 'if true { return 9 } return compute'), 'no parallel group executed'),
        ]:
            with self.subTest(reason=reason):
                self.probe(source, reason)


if __name__ == '__main__':
    unittest.main()

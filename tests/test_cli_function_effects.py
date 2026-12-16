"""The effects CLI reports lowered-IR summaries without executing programs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class FunctionEffectsCliTests(unittest.TestCase):
    def run_cli(self, source_text):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'program.crk'
            source.write_text(source_text)
            return subprocess.run([sys.executable, ROOT / 'crank', 'effects', source],
                                  capture_output=True, text=True, timeout=20)

    def test_valid_report_is_deterministic_and_observational(self):
        source = 'fn scalar(x:i32)->i32 {return x} fn main()->i32 {return 0}'
        first = self.run_cli(source)
        second = self.run_cli(source)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertEqual((report['schema'], report['version']), ('uni.function_effects', 3))
        self.assertIn('Informational', report['scope'])
        self.assertEqual(sorted(report['functions']), ['main', 'scalar'])
        self.assertFalse(report['functions']['scalar']['may_mutable_state'])
        self.assertEqual(report['functions']['scalar']['uses'], {})

    def test_every_spawn_names_its_batch_or_why_the_caller_runs_it(self):
        result = self.run_cli('''error Error { include task.Error, Odd = "odd" }
fn count(n: i64) -> i64 {
    mut sum: i64 = 0
    for i in 0..n { sum += i }
    return sum
}
fn shown(n: i64) -> i64 {
    print(n)
    return count(n)
}
fn shorter(n: i64) -> i64 { return n + 1 }
fn odd(n: i64) -> Error!i64 {
    if n == 1 { fail Error.Odd }
    return count(n)
}
fn work(host: ref Host) -> Error!void {
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let a = try spawn tasks, count(1)
        let b = try spawn tasks, count(2)
        print("waits")
        let c = try spawn tasks, count(3)
        print("waits")
        let d = try spawn tasks, shown(4)
        let e = try spawn tasks, shorter(5)
    }
    try task_scope quick = task.scope(task.parallel(host), task.Policy.fail_fast) {
        let f = try spawn quick, odd(6)
        let g = try spawn quick, odd(7)
    }
    try task_scope alone = task.scope(task.sequential(), task.Policy.join_all) {
        let h = try spawn alone, count(8)
    }
}
fn main(host: Host) { work(ref host) catch |e| print(error_message(e)) }
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        tasks = {entry['task']: entry for entry in json.loads(result.stdout)['tasks']}
        self.assertEqual([tasks[name].get('beside') for name in 'ab'], [['b'], ['a']])
        self.assertEqual(tasks['a']['runs'], 'pool')
        self.assertEqual({name: tasks[name]['because'] for name in 'cdefgh'}, {
            'c': 'line 22 waits for it, and no other task is spawned before that',
            'd': 'it calls print on line 8',
            'e': 'it is so short that the pool costs more than it',
            'f': 'when it fails, a later task does not run',
            'g': 'a task before it can fail or cancel the scope, and then it does not run',
            'h': 'the scope has the executor task.sequential()'})
        self.assertEqual({tasks[name]['runs'] for name in 'cdefgh'}, {'caller'})

    def test_malformed_source_keeps_checker_error_status(self):
        result = self.run_cli('fn main( {')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        self.assertTrue(result.stderr)

    def test_foreign_call_is_reported_without_invoking_foreign_code(self):
        result = self.run_cli('extern "C" fn foreign_value(x:i32)->i32; '
                              'fn main()->i32 {unsafe {return foreign_value(1)}}')
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report['functions']['main']['may_foreign'])
        self.assertTrue(report['functions']['main']['may_unknown'])
        self.assertEqual(report['functions']['main']['uses'],
                         {'extern': ['main', 'foreign_value'], 'unsafe': ['main', 'unsafe']})


if __name__ == '__main__':
    unittest.main()
